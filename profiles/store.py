"""档案系统（profiles）：一个对象一份档案，声纹/照片只是「证据」。

设计要点（见 docs/设计-声纹与人声档案系统.md）：
  * `people` 表是唯一权威名单；声纹样本、人脸样本都挂在 person_id 上
  * 证据按人分目录：data/profiles/<profile_id>/{voice,face}/
  * 识别返回 person_id，**不按名字对齐**（改名不断档）
  * 一个可以有多条样本，匹配时取最高分
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
PROFILES_DIR = ROOT / "data" / "profiles"
DB_PATH = PROFILES_DIR / "profiles.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS people (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  display_name  TEXT NOT NULL UNIQUE,
  aliases_json  TEXT DEFAULT '[]',
  gender        TEXT DEFAULT '?',
  birth         TEXT DEFAULT '',
  relation      TEXT DEFAULT '',
  note          TEXT DEFAULT '',
  avatar        TEXT DEFAULT '',
  voice_binding TEXT DEFAULT '',
  enabled       INTEGER DEFAULT 1,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS voice_samples (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  person_id  INTEGER NOT NULL,
  wav_path   TEXT NOT NULL DEFAULT '',
  emb_path   TEXT NOT NULL,
  dur_sec    REAL DEFAULT 0,
  snr_db     REAL DEFAULT 0,
  device     TEXT DEFAULT '',
  model      TEXT DEFAULT 'campplus',
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS face_samples (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  person_id  INTEGER NOT NULL,
  img_path   TEXT NOT NULL DEFAULT '',
  emb_path   TEXT NOT NULL DEFAULT '',
  quality    REAL DEFAULT 0,
  model      TEXT DEFAULT 'buffalo_l',
  created_at TEXT NOT NULL,
  label      TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS events (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  person_id INTEGER,
  kind      TEXT,
  sim       REAL DEFAULT 0,
  ok        INTEGER DEFAULT 1,
  at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_voice_person ON voice_samples(person_id);
CREATE INDEX IF NOT EXISTS idx_face_person  ON face_samples(person_id);
CREATE INDEX IF NOT EXISTS idx_events_at    ON events(at);
"""


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- 声纹向量

_extractor = None
_extractor_lock = threading.Lock()


def get_extractor():
    """惰性加载 CAM++ 声纹提取器（与现役声纹识别用同一个模型）。"""
    global _extractor
    with _extractor_lock:
        if _extractor is not None:
            return _extractor
        try:
            import sys

            if str(ROOT) not in sys.path:
                sys.path.insert(0, str(ROOT))
            from ASR.speaker.extractor import SpeakerExtractor
            from ASR.stream.config import SpeakerConfig

            cfg = SpeakerConfig()
            _extractor = SpeakerExtractor(
                model_path=cfg.resolve_model_path(),
                sample_rate=16000,
                num_threads=cfg.num_threads,
                provider="cpu",
            )
            dummy = np.zeros(16000, dtype=np.int16)
            _extractor.extract(dummy)
            if not getattr(_extractor, "is_loaded", False):
                print("[persons] 声纹提取器没加载成功")
                _extractor = None
        except Exception as e:
            print(f"[persons] 声纹提取器加载失败：{type(e).__name__}: {e}")
            _extractor = None
        return _extractor


def embed_audio(audio_int16: np.ndarray):
    """一段 16k int16 音频 → 归一化声纹向量；失败返回 None。"""
    ext = get_extractor()
    if ext is None:
        return None
    try:
        emb = ext.extract(np.asarray(audio_int16, dtype=np.int16))
        if emb is None or len(emb) == 0:
            return None
        v = np.asarray(emb, dtype=np.float32).reshape(-1)
        n = float(np.linalg.norm(v))
        return v / n if n > 1e-6 else None
    except Exception as e:
        print(f"[persons] 提取声纹失败：{type(e).__name__}: {e}")
        return None


def audio_quality(audio_int16: np.ndarray) -> dict:
    """注册门槛用的几个数：时长、是否削顶、信噪比粗估。"""
    a = np.asarray(audio_int16, dtype=np.float32)
    if a.size == 0:
        return {"dur_sec": 0.0, "clipped": 1.0, "snr_db": 0.0, "rms_dbfs": -120.0}
    dur = a.size / 16000.0
    peak = float(np.max(np.abs(a)))
    clipped = float(np.mean(np.abs(a) >= 32000))
    rms = float(np.sqrt(np.mean(a * a)))
    rms_dbfs = 20 * np.log10(max(rms, 1e-6) / 32768.0)
    # 粗估：取最安静的 10% 当噪声底
    frame = 1600
    frames = [float(np.sqrt(np.mean(a[i:i + frame] ** 2)))
              for i in range(0, max(len(a) - frame, 1), frame)]
    frames = [f for f in frames if f > 0] or [1e-6]
    noise = float(np.percentile(frames, 10)) or 1e-6
    snr = 20 * np.log10(max(rms, 1e-6) / noise)
    return {"dur_sec": round(dur, 2), "clipped": round(clipped, 3),
            "snr_db": round(snr, 1), "rms_dbfs": round(rms_dbfs, 1)}


# ---------------------------------------------------------------- 人脸向量

_face_det = None
_face_lock = threading.Lock()
_face_state = {"ready": False, "loading": False, "error": "", "model": "buffalo_l",
               "load_sec": 0.0}


def face_status() -> dict:
    """给界面看的：模型是哪个、装了没、正在加载没。"""
    return dict(_face_state, ready=_face_det is not None)


def get_face_detector():
    """惰性加载 insightface（跟 CV 服务同一套 buffalo_l）。

    注意：**注册/比对一律关掉活体**。开着的时候静态照片会被判成「假脸」，
    之后 insightface 就不抽向量了，表现是「明明有张脸却检测不到」。
    """
    global _face_det
    if _face_det is not None:
        return _face_det
    with _face_lock:
        if _face_det is not None:
            return _face_det
        import copy
        import sys

        _face_state.update(loading=True, error="")
        t0 = time.time()
        try:
            cv_dir = str(ROOT / "CV")
            if cv_dir not in sys.path:
                sys.path.insert(0, cv_dir)      # CV 服务就是这么加的：cv 包在 CV/ 下
            from cv.config import load_config
            from cv.face.detector import FaceDetector

            cfg = copy.deepcopy(load_config())
            cfg.liveness.enable = False
            _face_det = FaceDetector(cfg)
            _face_state.update(ready=True, loading=False, load_sec=round(time.time() - t0, 1),
                               model=getattr(cfg.face, "model", "buffalo_l"))
        except Exception as e:
            _face_state.update(ready=False, loading=False,
                               error=f"{type(e).__name__}: {e}",
                               load_sec=round(time.time() - t0, 1))
            print(f"[profiles] 人脸模型加载失败：{type(e).__name__}: {e}")
        return _face_det


def normalize_image(blob: bytes, ext: str) -> tuple[bytes, str]:
    """把 ico / webp / bmp / gif 之类转成浏览器稳当显示的 png；转换失败就原样存。"""
    import io

    ext = (ext or "").lower()
    if ext in (".jpg", ".jpeg", ".png"):
        return blob, ext
    try:
        from PIL import Image

        im = Image.open(io.BytesIO(blob)).convert("RGB")
        buf = io.BytesIO()
        im.save(buf, "PNG")
        return buf.getvalue(), ".png"
    except Exception:
        return blob, ".png"


def detect_faces(data: bytes) -> tuple[list[dict], str]:
    """图片字节 → (人脸列表, 说明)。人脸按面积从大到小排，第一张就是「主角」。"""
    import io

    import cv2

    if not data:
        return [], "图片是空的"
    img = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:                              # ico / webp 之类 cv2 读不了，交给 PIL
        try:
            from PIL import Image

            im = Image.open(io.BytesIO(data)).convert("RGB")
            img = np.array(im)[:, :, ::-1].copy()
        except Exception:
            return [], "这张图片读不出来（格式不支持或文件坏了）"
    det = get_face_detector()
    if det is None:
        return [], f"人脸模型没加载起来（{_face_state.get('error') or '原因未知'}）"
    h, w = img.shape[:2]
    out = []
    for f in det.detect(img):
        x1, y1, x2, y2 = (int(v) for v in f.bbox)
        out.append({"embedding": np.asarray(f.embedding, dtype=np.float32).reshape(-1),
                    "det_score": float(f.det_score), "bbox": [x1, y1, x2, y2],
                    "area": max(0, x2 - x1) * max(0, y2 - y1), "size": [w, h]})
    out.sort(key=lambda d: d["area"], reverse=True)
    if not out:
        return [], "这张里没检测到人脸（图标、卡通、风景都不算；要当头像请用「上传头像」）"
    return out, ("" if len(out) == 1 else f"这张里有 {len(out)} 张脸，用最大的那张")


# ---------------------------------------------------------------- 存储

def _split_aliases(raw) -> list[str]:
    """aliases_json / list → 去空去重的字符串列表（保持原顺序）。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except Exception:
            raw = []
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[str] = []
    for x in raw:
        s = str(x or "").strip()
        if s and s not in out:
            out.append(s)
    return out


def _resolve_rel(rel: str) -> Path:
    """库里的路径（相对 ROOT）→ 绝对 Path；绝对路径原样返回。"""
    p = Path(str(rel or ""))
    return p if p.is_absolute() else (ROOT / p)


def _rel_to_root(p: Path) -> str:
    """Path → 相对 ROOT 的字符串（沿用库里写法；Windows 下是反斜杠串）。"""
    try:
        return str(p.relative_to(ROOT))
    except Exception:
        pass
    try:
        return str(p.resolve().relative_to(ROOT.resolve()))
    except Exception:
        return str(p)


def _unique_dest(dst_dir: Path, filename: str) -> Path:
    """目标目录里同名文件已存在时自动加 _1/_2… 后缀（保留扩展名）。"""
    base = Path(str(filename or "file")).name
    stem = Path(base).stem or "file"
    ext = Path(base).suffix
    cand = dst_dir / base
    i = 1
    while cand.exists():
        cand = dst_dir / f"{stem}_{i}{ext}"
        i += 1
    return cand


# ---------------------------------------------------------------- TTS 音色绑定校验（C2d）
# 配置路径按本文件位置固定取项目 config/，不走 ROOT（ROOT 会被测试 monkeypatch
# 到临时目录）；测试可 monkeypatch 这两个变量来换一套临时配置。
_PROJECT_CONFIG_ROOT = Path(__file__).resolve().parents[1]
TTS_REGISTRY_PATH = _PROJECT_CONFIG_ROOT / "config" / "tts_voices.json"
TTS_LAUNCHER_PATH = _PROJECT_CONFIG_ROOT / "config" / "launcher.json"


def load_tts_registry() -> dict:
    """每次现读 config/tts_voices.json（不写死引擎 / 音色清单）。"""
    try:
        if TTS_REGISTRY_PATH.is_file():
            data = json.loads(TTS_REGISTRY_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def current_tts_engine(reg: dict | None = None) -> str:
    """当前播报引擎：先读 config/launcher.json 的 tts.engine（start_all 用它
    传 --tts-engine），读不到时回退注册表的 default_engine。"""
    try:
        if TTS_LAUNCHER_PATH.is_file():
            data = json.loads(TTS_LAUNCHER_PATH.read_text(encoding="utf-8"))
            eng = str(((data or {}).get("tts") or {}).get("engine") or "").strip().lower()
            if eng:
                return eng
    except Exception:
        pass
    if reg is None:
        reg = load_tts_registry()
    return str((reg or {}).get("default_engine") or "").strip().lower()


def _moss_voice_ids() -> list[str]:
    """MOSS 的音色不在 tts_voices.json 里（从运行时源码扫），走现成扫描接口。"""
    try:
        import sys

        proj_root = str(Path(__file__).resolve().parents[1])
        if proj_root not in sys.path:
            sys.path.insert(0, proj_root)
        from launcher.config_store import list_engine_voices

        out = []
        for v in list_engine_voices("moss"):
            if v.get("id") and v.get("ready", True):
                out.append(str(v["id"]))
        return out
    except Exception:
        return []


def engine_voice_ids(engine: str, reg: dict | None = None) -> list[str]:
    """某个引擎当前可用（ready）的音色 id 列表；引擎没配置时返回空。"""
    if reg is None:
        reg = load_tts_registry()
    reg = reg if isinstance(reg, dict) else {}
    eng = str(engine or "").strip().lower()
    engines = reg.get("engines") or {}
    if not eng or eng not in engines:
        return []
    if eng == "moss":
        return _moss_voice_ids()
    out: list[str] = []
    for key, v in (reg.get("voices") or {}).items():
        if not isinstance(v, dict):
            continue
        if str(v.get("engine") or "gsv").strip().lower() != eng:
            continue
        if not v.get("ready"):
            continue
        out.append(str(key))
    return out


def voice_binding_problem(voice_binding: str, engine: str,
                          reg: dict | None = None) -> str:
    """绑定音色在当前引擎能不能播；能播 / 空绑定返回 ""，否则返回中文原因。

    只做判断，不改绑定；health 与 Controller 播报点共用这一条口径。
    """
    vb = str(voice_binding or "").strip()
    if not vb:
        return ""
    if reg is None:
        reg = load_tts_registry()
    reg = reg if isinstance(reg, dict) else {}
    eng = str(engine or "").strip().lower()
    engines = reg.get("engines") or {}
    if not eng:
        return "还没配置当前播报引擎"
    if eng not in engines:
        return f"当前播报引擎 {eng} 不在 config/tts_voices.json 里"
    voices = reg.get("voices") or {}
    vinfo = voices.get(vb) if isinstance(voices, dict) else None
    other = ""
    if isinstance(vinfo, dict):
        other = str(vinfo.get("engine") or "gsv").strip().lower()
    if eng == "moss":
        if other and other != "moss":
            return f"它属于 {other} 引擎"
        if vb in engine_voice_ids("moss", reg):
            return ""
        return "它不在当前引擎 moss 的可用音色列表里"
    if not isinstance(vinfo, dict):
        return f"音色清单里没有「{vb}」"
    if other != eng:
        return f"它属于 {other} 引擎"
    if not vinfo.get("ready"):
        return "它缺模型/还没就绪"
    return ""


# ---------------------------------------------------------------- 导出 / 导入 zip（C2c）

ZIP_FORMAT = "assistant-profiles"
ZIP_VERSION = 1
ZIP_MAX_ENTRIES = 1000
ZIP_MAX_TOTAL_BYTES = 512 * 1024 * 1024
ZIP_MAX_ENTRY_BYTES = 128 * 1024 * 1024
ZIP_MAX_MANIFEST_BYTES = 4 * 1024 * 1024
ZIP_MAX_PROFILES = 500
ZIP_ALLOWED_VOICE_EXT = (".npy", ".wav")
ZIP_ALLOWED_FACE_EXT = (".jpg", ".jpeg", ".png", ".npy", ".webp", ".bmp", ".gif")
ZIP_ALLOWED_AVATAR_EXT = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".ico")


def _zip_allowed_rel(rel: str) -> bool:
    """档案目录内的相对路径（posix）是否是允许打包/导入的类型。"""
    if not rel or "\\" in rel or rel.startswith("/") or ":" in rel:
        return False
    parts = rel.split("/")
    if any(x in ("", ".", "..") for x in parts):
        return False
    if len(parts) == 1:
        fn = parts[0]
        return (Path(fn).stem.lower() == "avatar"
                and Path(fn).suffix.lower() in ZIP_ALLOWED_AVATAR_EXT)
    if len(parts) == 2 and parts[0] in ("voice", "face"):
        ext = Path(parts[1]).suffix.lower()
        allowed = ZIP_ALLOWED_VOICE_EXT if parts[0] == "voice" else ZIP_ALLOWED_FACE_EXT
        return ext in allowed and bool(Path(parts[1]).stem)
    return False


def _zip_rel_matches(rel: str, expect: str) -> bool:
    if expect == "avatar":
        return "/" not in rel and Path(rel).stem.lower() == "avatar"
    if expect == "voice_emb":
        return rel.startswith("voice/") and rel.lower().endswith(".npy")
    if expect == "voice_wav":
        return rel.startswith("voice/") and rel.lower().endswith(".wav")
    if expect == "face_img":
        return (rel.startswith("face/") and not rel.lower().endswith(".npy")
                and Path(rel).suffix.lower() in ZIP_ALLOWED_FACE_EXT)
    if expect == "face_emb":
        return rel.startswith("face/") and rel.lower().endswith(".npy")
    return False


def _zip_parse_member(name: str, is_dir: bool):
    """校验 zip 条目路径 → (kind, old_id, rel)。

    kind: "manifest" | "file" | "dir"。只允许 manifest.json 与
    data/profiles/<数字id>/{voice,face}/<文件名>、data/profiles/<id>/avatar.<ext>
    （以及合法目录占位）。拒绝绝对路径、盘符、反斜杠、`..`/`.`、NUL/控制字符、
    隐藏文件、尾部空格/点、白名单外的扩展名。
    """
    if not isinstance(name, str) or not name:
        raise ValueError("压缩包里有空文件名")
    if "\x00" in name or any(ord(c) < 32 for c in name):
        raise ValueError(f"压缩包路径含非法控制字符，拒绝导入：{name!r}")
    if "\\" in name:
        raise ValueError(f"压缩包路径不合法（含反斜杠），拒绝导入：{name}")
    if name.startswith("/"):
        raise ValueError(f"压缩包里有绝对路径，拒绝导入：{name}")
    if len(name) >= 2 and name[0].isalpha() and name[1] == ":":
        raise ValueError(f"压缩包里有绝对路径（盘符），拒绝导入：{name}")
    if len(name) > 512:
        raise ValueError(f"压缩包路径太长，拒绝导入：{name[:60]}...")
    raw = name[:-1] if (is_dir and name.endswith("/")) else name
    parts = raw.split("/")
    if any(x in ("", ".", "..") for x in parts):
        raise ValueError(f"压缩包里有不安全的路径（.. 或 .），拒绝导入：{name}")
    for x in parts:
        if (len(x) > 150 or x.startswith(".") or x.endswith(" ") or x.endswith(".")
                or any(ch in x for ch in ':*?\"<>|')):
            raise ValueError(f"压缩包路径不合法，拒绝导入：{name}")
    if parts == ["manifest.json"]:
        if is_dir:
            raise ValueError(f"压缩包路径不合法：{name}")
        return ("manifest", "", "")
    if is_dir:
        if parts in (["data"], ["data", "profiles"]):
            return ("dir", "", "")
        if len(parts) == 3 and parts[:2] == ["data", "profiles"] and parts[2].isdigit():
            return ("dir", parts[2], "")
        if (len(parts) == 4 and parts[:2] == ["data", "profiles"]
                and parts[2].isdigit() and parts[3] in ("voice", "face")):
            return ("dir", parts[2], parts[3])
        raise ValueError(f"压缩包里出现了不允许的目录：{name}")
    if len(parts) < 4 or parts[0] != "data" or parts[1] != "profiles":
        raise ValueError(f"压缩包里出现了不允许的路径：{name}")
    old_id = parts[2]
    if not old_id.isdigit() or len(old_id) > 18:
        raise ValueError(f"压缩包路径里的档案编号不合法：{name}")
    rel_parts = parts[3:]
    if len(rel_parts) == 1:
        fn = rel_parts[0]
        if (Path(fn).stem.lower() != "avatar"
                or Path(fn).suffix.lower() not in ZIP_ALLOWED_AVATAR_EXT):
            raise ValueError(f"压缩包里出现了不允许的头像文件：{name}")
        return ("file", old_id, fn)
    if len(rel_parts) == 2 and rel_parts[0] in ("voice", "face"):
        fn = rel_parts[1]
        allowed = ZIP_ALLOWED_VOICE_EXT if rel_parts[0] == "voice" else ZIP_ALLOWED_FACE_EXT
        if Path(fn).suffix.lower() not in allowed or not Path(fn).stem:
            raise ValueError(f"压缩包里出现了不允许的文件类型：{name}")
        return ("file", old_id, f"{rel_parts[0]}/{fn}")
    raise ValueError(f"压缩包里出现了不允许的路径：{name}")


def _zip_safe_ref(raw, old_id: str, expect: str) -> str:
    """校验 manifest 里引用的档案内相对路径；空返回空串，非法抛中文 ValueError。"""
    s = str(raw or "").strip()
    if not s:
        return ""
    if "\\" in s:
        raise ValueError(f"manifest.json 里的文件路径不合法（含反斜杠）：{s}")
    kind, _oid, rel = _zip_parse_member(f"data/profiles/{old_id}/{s}", False)
    if kind != "file" or not _zip_rel_matches(rel, expect):
        raise ValueError(f"manifest.json 里的文件类型不对：{s}")
    return rel


def _zip_num(v, default: float = 0.0) -> float:
    try:
        x = float(v)
        if x != x or x in (float("inf"), float("-inf")):
            return default
        return x
    except Exception:
        return default


def _zip_unique_name(base: str, used: set[str]) -> tuple[str, bool]:
    """重名固定规则：不覆盖，自动加「（导入）」/「（导入 2）」后缀。"""
    if base not in used:
        return base, False
    cand = f"{base}（导入）"
    i = 2
    while cand in used:
        cand = f"{base}（导入 {i}）"
        i += 1
    return cand, True


class ProfileStore:
    def __init__(self, db_path: Path | str | None = None):
        # 不把 DB_PATH 固化成默认参数：测试 monkeypatch PROFILES_DIR 后新建实例即可落到临时目录。
        self.db_path = Path(db_path) if db_path is not None else (PROFILES_DIR / "profiles.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._mat: np.ndarray | None = None
        self._mat_ids: list[int] = []
        self._mat_sids: list[int] = []
        self._mat_stamp = 0.0
        self._init_db()

    # ---- 基础设施 ----
    def _conn(self):
        con = sqlite3.connect(str(self.db_path), timeout=10)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA foreign_keys=ON")
        return con

    def _init_db(self):
        with self._lock:
            con = self._conn()
            try:
                con.executescript(SCHEMA)
                # 老库补列：人脸样本记「这是哪个角度/部位」（引导录制用，2026-12-04）
                cols = {r[1] for r in con.execute("PRAGMA table_info(face_samples)")}
                if "label" not in cols:
                    con.execute("ALTER TABLE face_samples ADD COLUMN label TEXT DEFAULT ''")
                con.commit()
            finally:
                con.close()

    def person_dir(self, pid: int, kind: str = "") -> Path:
        p = PROFILES_DIR / str(pid)
        if kind:
            p = p / kind
        p.mkdir(parents=True, exist_ok=True)
        return p

    # ---- 人物 ----
    def list_profiles(self) -> list[dict]:
        with self._lock:
            con = self._conn()
            try:
                rows = con.execute("""
                    SELECT p.*,
                      (SELECT COUNT(*) FROM voice_samples v WHERE v.person_id=p.id) AS voice_n,
                      (SELECT COUNT(*) FROM face_samples f  WHERE f.person_id=p.id) AS face_n,
                      (SELECT MAX(at) FROM events e WHERE e.person_id=p.id AND e.ok=1) AS last_seen
                    FROM people p ORDER BY p.id
                """).fetchall()
                out = []
                for r in rows:
                    d = dict(r)
                    try:
                        d["aliases"] = json.loads(d.pop("aliases_json") or "[]")
                    except Exception:
                        d["aliases"] = []
                    out.append(d)
                return out
            finally:
                con.close()

    def get(self, pid: int) -> dict | None:
        for p in self.list_profiles():
            if int(p["id"]) == int(pid):
                p["voice_samples"] = self.list_samples(pid, "voice")
                p["face_samples"] = self.list_samples(pid, "face")
                return p
        return None

    def create(self, display_name: str, **fields) -> dict:
        name = (display_name or "").strip()
        if not name:
            raise ValueError("名字不能为空")
        aliases = fields.get("aliases") or []
        ts = _now()
        with self._lock:
            con = self._conn()
            try:
                cur = con.execute(
                    """INSERT INTO people(display_name, aliases_json, gender, birth,
                                          relation, note, avatar, voice_binding,
                                          enabled, created_at, updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (name, json.dumps(aliases, ensure_ascii=False),
                     fields.get("gender") or "?", fields.get("birth") or "",
                     fields.get("relation") or "", fields.get("note") or "",
                     fields.get("avatar") or "", fields.get("voice_binding") or "",
                     1, ts, ts))
                pid = int(cur.lastrowid)
                con.commit()
            except sqlite3.IntegrityError:
                con.close()
                raise ValueError(f"已经有叫「{name}」的人了")
            finally:
                try:
                    con.close()
                except Exception:
                    pass
        self.person_dir(pid, "voice")
        self.person_dir(pid, "face")
        return self.get(pid) or {"id": pid, "display_name": name}

    def update(self, pid: int, **fields) -> dict | None:
        allowed = {"display_name", "gender", "birth", "relation", "note",
                   "avatar", "voice_binding", "enabled"}
        sets, vals = [], []
        aliases = fields.pop("aliases", None)
        if aliases is not None:
            sets.append("aliases_json=?")
            vals.append(json.dumps(list(aliases), ensure_ascii=False))
        for k, v in fields.items():
            if k in allowed:
                sets.append(f"{k}=?")
                vals.append(int(v) if k == "enabled" else v)
        if not sets:
            return self.get(pid)
        sets.append("updated_at=?")
        vals.append(_now())
        vals.append(pid)
        with self._lock:
            con = self._conn()
            try:
                con.execute(f"UPDATE people SET {', '.join(sets)} WHERE id=?", vals)
                con.commit()
            except sqlite3.IntegrityError as e:
                con.close()
                raise ValueError(f"改名失败：{e}")
            finally:
                try:
                    con.close()
                except Exception:
                    pass
        return self.get(pid)

    def delete(self, pid: int, purge: bool = True) -> bool:
        with self._lock:
            con = self._conn()
            try:
                con.execute("DELETE FROM voice_samples WHERE person_id=?", (pid,))
                con.execute("DELETE FROM face_samples WHERE person_id=?", (pid,))
                con.execute("DELETE FROM events WHERE person_id=?", (pid,))
                cur = con.execute("DELETE FROM people WHERE id=?", (pid,))
                con.commit()
                ok = cur.rowcount > 0
            finally:
                con.close()
        if ok and purge:
            import shutil

            shutil.rmtree(PROFILES_DIR / str(pid), ignore_errors=True)
        self._mat_stamp = 0.0
        return ok

    # ---- 合并（重复档案） ----
    @staticmethod
    def _merge_pid(v, label: str) -> int:
        if isinstance(v, bool):
            raise ValueError(f"{label}不合法（必须是正整数）")
        if isinstance(v, int):
            n = v
        elif isinstance(v, str) and v.strip().isdigit():
            n = int(v.strip())
        else:
            raise ValueError(f"{label}不合法（必须是正整数）")
        if n <= 0:
            raise ValueError(f"{label}不合法（必须是正整数）")
        return n

    @staticmethod
    def _person_row(con, pid: int) -> dict | None:
        r = con.execute("SELECT * FROM people WHERE id=?", (pid,)).fetchone()
        return dict(r) if r else None

    def _build_merge_plan(self, con, from_row: dict, to_row: dict) -> dict:
        """只读算一遍：预览和真执行共用，保证「看到什么就做什么」。"""
        fid = int(from_row["id"])
        tid = int(to_row["id"])
        voice_rows = [dict(r) for r in con.execute(
            "SELECT * FROM voice_samples WHERE person_id=? ORDER BY id",
            (fid,)).fetchall()]
        face_rows = [dict(r) for r in con.execute(
            "SELECT * FROM face_samples WHERE person_id=? ORDER BY id",
            (fid,)).fetchall()]
        ev_n = int(con.execute(
            "SELECT COUNT(*) FROM events WHERE person_id=?", (fid,)).fetchone()[0])

        a_aliases = _split_aliases(to_row.get("aliases_json"))
        b_aliases = _split_aliases(from_row.get("aliases_json"))
        a_name = str(to_row.get("display_name") or "").strip()
        b_name = str(from_row.get("display_name") or "").strip()

        # 候选别名：B 的显示名（不同名才加） + B 的 aliases（内部先去重）
        cand: list[str] = []
        if b_name and b_name != a_name:
            cand.append(b_name)
        for al in b_aliases:
            if al and al not in cand:
                cand.append(al)
        aliases_add = [x for x in cand if x not in a_aliases]
        aliases_duplicate = [x for x in cand if x in a_aliases]
        aliases_final = list(a_aliases) + list(aliases_add)

        # 要新增的别名是否跟第三方档案重名（只提醒，不拦合并）
        others = [dict(r) for r in con.execute(
            "SELECT id, display_name, aliases_json FROM people WHERE id NOT IN (?,?)",
            (fid, tid)).fetchall()]
        conflicts = []
        for alias in aliases_add:
            hit = []
            for o in others:
                o_name = str(o.get("display_name") or "").strip()
                o_aliases = _split_aliases(o.get("aliases_json"))
                if alias == o_name or alias in o_aliases:
                    hit.append({"id": int(o["id"]), "name": o_name})
            if hit:
                conflicts.append({
                    "alias": alias,
                    "with": hit,
                    "with_ids": [h["id"] for h in hit],
                    "with_names": [h["name"] for h in hit],
                })

        a_avatar = str(to_row.get("avatar") or "").strip()
        b_avatar = str(from_row.get("avatar") or "").strip()
        if a_avatar:
            avatar_action = "keep_to"
            avatar_final = a_avatar
        elif b_avatar and _resolve_rel(b_avatar).is_file():
            avatar_action = "use_from"
            avatar_final = b_avatar
        else:
            avatar_action = "none"
            avatar_final = ""

        return {
            "from_id": fid,
            "to_id": tid,
            "from_name": b_name,
            "to_name": a_name,
            "voice_rows": voice_rows,
            "face_rows": face_rows,
            "voice_samples": len(voice_rows),
            "face_samples": len(face_rows),
            "samples": len(voice_rows) + len(face_rows),
            "events": ev_n,
            "aliases_add": aliases_add,
            "aliases_duplicate": aliases_duplicate,
            "aliases_final": aliases_final,
            "alias_conflicts": conflicts,
            "from_avatar": b_avatar,
            "to_avatar": a_avatar,
            "avatar_action": avatar_action,
            "avatar_final": avatar_final,
            "from_enabled": bool(from_row.get("enabled", 1)),
            "to_enabled": bool(to_row.get("enabled", 1)),
        }

    @staticmethod
    def _merge_summary(plan: dict, confirm: bool, executed: bool) -> dict:
        preview = {
            "from_id": plan["from_id"],
            "to_id": plan["to_id"],
            "from_name": plan["from_name"],
            "to_name": plan["to_name"],
            "voice_samples": plan["voice_samples"],
            "face_samples": plan["face_samples"],
            "samples": plan["samples"],
            "events": plan["events"],
            "aliases_add": list(plan["aliases_add"]),
            "aliases_duplicate": list(plan["aliases_duplicate"]),
            "aliases_final": list(plan["aliases_final"]),
            "alias_conflicts": [dict(x) for x in plan["alias_conflicts"]],
            "avatar_action": plan["avatar_action"],
            "avatar_from": plan["from_avatar"],
            "avatar_to": plan["avatar_final"],
            "from_enabled": plan["from_enabled"],
            "to_enabled": plan["to_enabled"],
        }
        return {
            "ok": True,
            "confirm": bool(confirm),
            "executed": bool(executed),
            **preview,
            "preview": preview,
        }

    def merge(self, from_id: int, to_id: int, confirm: bool = False) -> dict:
        """把 from 档案合并进 to 档案（from 删除）。

        confirm 不为真：只返回预览（样本数/别名/冲突/头像规则），不搬文件、不改库。
        confirm 为真：锁内搬文件（记已搬清单）→ 单事务改库并删 from 行（失败则搬回文件）
        → 删 from 目录 → `_mat_stamp = 0.0` 清声纹矩阵缓存。
        """
        import shutil

        fid = self._merge_pid(from_id, "来源编号 from_id")
        tid = self._merge_pid(to_id, "目标编号 to_id")
        if fid == tid:
            raise ValueError("不能把档案合并到自己（from_id 与 to_id 相同）")

        with self._lock:
            con = self._conn()
            try:
                from_row = self._person_row(con, fid)
                to_row = self._person_row(con, tid)
                if from_row is None:
                    raise ValueError(f"找不到要合并的档案（from_id={fid}）")
                if to_row is None:
                    raise ValueError(f"找不到目标档案（to_id={tid}）")
                plan = self._build_merge_plan(con, from_row, to_row)
            finally:
                con.close()

            if not confirm:
                return self._merge_summary(plan, confirm=False, executed=False)

            moved: list[tuple[Path, Path]] = []
            moved_map: dict[str, Path] = {}
            missing: list[str] = []
            voice_updates: list[tuple[int, str, str]] = []
            face_updates: list[tuple[int, str, str]] = []

            def move_one(src: Path, dst_dir: Path, filename: str = "") -> Path:
                key = str(src)
                if key in moved_map:
                    return moved_map[key]
                if src.parent.resolve() == dst_dir.resolve():
                    moved_map[key] = src
                    return src
                dst = _unique_dest(dst_dir, filename or src.name)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
                moved.append((src, dst))
                moved_map[key] = dst
                return dst

            a_root = PROFILES_DIR / str(tid)
            a_voice = a_root / "voice"
            a_face = a_root / "face"
            had_a_voice = a_voice.is_dir()
            had_a_face = a_face.is_dir()
            had_a_root = a_root.is_dir()

            try:
                a_voice.mkdir(parents=True, exist_ok=True)
                a_face.mkdir(parents=True, exist_ok=True)

                # 1) 锁内搬文件（先不动库），记下每行对应的新路径
                for s in plan["voice_rows"]:
                    sid = int(s["id"])
                    emb_new = ""
                    wav_new = ""
                    if s.get("emb_path"):
                        src = _resolve_rel(str(s["emb_path"]))
                        if src.is_file():
                            emb_new = _rel_to_root(move_one(src, a_voice))
                        else:
                            missing.append(str(s["emb_path"]))
                    if s.get("wav_path"):
                        src = _resolve_rel(str(s["wav_path"]))
                        if src.is_file():
                            wav_new = _rel_to_root(move_one(src, a_voice))
                        else:
                            missing.append(str(s["wav_path"]))
                    voice_updates.append((sid, emb_new, wav_new))

                for f in plan["face_rows"]:
                    sid = int(f["id"])
                    img_new = ""
                    emb_new = ""
                    if f.get("img_path"):
                        src = _resolve_rel(str(f["img_path"]))
                        if src.is_file():
                            img_new = _rel_to_root(move_one(src, a_face))
                        else:
                            missing.append(str(f["img_path"]))
                    if f.get("emb_path"):
                        src = _resolve_rel(str(f["emb_path"]))
                        if src.is_file():
                            emb_new = _rel_to_root(move_one(src, a_face))
                        else:
                            missing.append(str(f["emb_path"]))
                    face_updates.append((sid, img_new, emb_new))

                avatar_for_db: str | None = None
                if plan["avatar_action"] == "use_from":
                    src = _resolve_rel(str(plan["from_avatar"]))
                    if src.is_file():
                        ext = src.suffix.lower() or ".png"
                        dst = move_one(src, a_root, "avatar" + ext)
                        avatar_for_db = _rel_to_root(dst)
                        plan["avatar_final"] = avatar_for_db
                    else:
                        plan["avatar_action"] = "none"
                        plan["avatar_final"] = ""
                        missing.append(str(plan["from_avatar"]))

                # 2) 单事务改库 + 删 from 行；失败则回滚事务并搬回文件
                db_err: Exception | None = None
                try:
                    con = self._conn()
                    try:
                        for sid, emb_rel, wav_rel in voice_updates:
                            con.execute(
                                "UPDATE voice_samples SET person_id=?, emb_path=?, wav_path=?"
                                " WHERE id=?",
                                (tid, emb_rel, wav_rel, sid))
                        for sid, img_rel, emb_rel in face_updates:
                            con.execute(
                                "UPDATE face_samples SET person_id=?, img_path=?, emb_path=?"
                                " WHERE id=?",
                                (tid, img_rel, emb_rel, sid))
                        con.execute("UPDATE events SET person_id=? WHERE person_id=?",
                                    (tid, fid))
                        aliases_json = json.dumps(plan["aliases_final"], ensure_ascii=False)
                        if avatar_for_db is not None:
                            con.execute(
                                "UPDATE people SET aliases_json=?, avatar=?, updated_at=?"
                                " WHERE id=?",
                                (aliases_json, avatar_for_db, _now(), tid))
                        else:
                            con.execute(
                                "UPDATE people SET aliases_json=?, updated_at=? WHERE id=?",
                                (aliases_json, _now(), tid))
                        con.execute("DELETE FROM people WHERE id=?", (fid,))
                        con.commit()
                    except Exception as e:
                        try:
                            con.rollback()
                        except Exception:
                            pass
                        db_err = e
                    finally:
                        con.close()
                except Exception as e:
                    db_err = e

                if db_err is not None:
                    raise db_err
            except Exception as e:
                # 回滚：把已经搬走的文件按相反顺序搬回原位
                back_errs: list[str] = []
                for src, dst in reversed(moved):
                    try:
                        if dst.exists() and not src.exists():
                            src.parent.mkdir(parents=True, exist_ok=True)
                            shutil.move(str(dst), str(src))
                    except Exception as re:
                        back_errs.append(f"{dst.name}→{src.name}: {re}")
                # 清理合并前本不存在的空目录
                for d, existed in ((a_voice, had_a_voice), (a_face, had_a_face),
                                    (a_root, had_a_root)):
                    if not existed:
                        try:
                            d.rmdir()
                        except OSError:
                            pass
                if back_errs:
                    raise ValueError(
                        "合并失败：数据库已回滚，但以下文件没搬回原位（"
                        + "；".join(back_errs) + "），请人工核对")
                raise ValueError(
                    "合并失败，文件和数据库都已恢复原状："
                    f"{type(e).__name__}: {e}")

            # 3) 删 from 目录 + 清声纹矩阵缓存
            shutil.rmtree(PROFILES_DIR / str(fid), ignore_errors=True)
            self._mat = None
            self._mat_stamp = 0.0

            out = self._merge_summary(plan, confirm=True, executed=True)
            out["moved_files"] = len({str(dst) for _, dst in moved})
            if missing:
                out["missing_files"] = missing[:20]
            out["profile"] = self.get(tid)
            return out

    # ---- 导出 / 导入 zip（C2c） ----
    def export_zip(self, ids: list[int] | None = None) -> bytes:
        """把全部（或指定 id）档案打成 zip 字节（内存流，不落 data/，不联网）。

        zip 只含 manifest.json + data/profiles/<旧id>/...（声纹 .npy/.wav、人脸图/.npy、
        头像）；不含 events 历史识别记录、profiles.db，也不含档案目录之外的文件。
        """
        import io
        import zipfile

        people = self.list_profiles()
        if ids is not None:
            want: list[int] = []
            for x in ids:
                try:
                    n = int(x)
                except Exception:
                    raise ValueError("要导出的档案编号不合法")
                if n <= 0:
                    raise ValueError("要导出的档案编号不合法")
                if n not in want:
                    want.append(n)
            by_id = {int(p["id"]): p for p in people}
            for n in want:
                if n not in by_id:
                    raise ValueError(f"找不到要导出的档案（id={n}）")
            people = [by_id[n] for n in want]
        if not people:
            raise ValueError("还没有档案可以导出")

        def _profile_root(pid: int) -> Path:
            return (PROFILES_DIR / str(pid)).resolve()

        def _rel_in_profile(raw, pid: int) -> str:
            s = str(raw or "").strip()
            if not s:
                return ""
            try:
                src = _resolve_rel(s)
                if src.is_symlink() or not src.is_file():
                    return ""
                root = _profile_root(pid)
                resolved = src.resolve()
                if not resolved.is_relative_to(root):
                    return ""
                rel = resolved.relative_to(root).as_posix()
            except Exception:
                return ""
            return rel if _zip_allowed_rel(rel) else ""

        manifest_profiles: list[dict] = []
        file_jobs: list[tuple[int, str, Path]] = []
        seen_arcs: set[str] = set()

        for p in people:
            pid = int(p["id"])
            root = _profile_root(pid)
            missing: list[str] = []

            def _take(raw, expect: str) -> str:
                rel = _rel_in_profile(raw, pid)
                if rel and _zip_rel_matches(rel, expect):
                    return rel
                if str(raw or "").strip():
                    nm = Path(str(raw).replace("\\", "/")).name
                    if nm:
                        missing.append(nm)
                return ""

            vs_out = []
            for srow in self.list_samples(pid, "voice"):
                vs_out.append({
                    "old_id": int(srow["id"]),
                    "emb": _take(srow.get("emb_path"), "voice_emb"),
                    "wav": _take(srow.get("wav_path"), "voice_wav"),
                    "dur_sec": _zip_num(srow.get("dur_sec"), 0.0),
                    "snr_db": _zip_num(srow.get("snr_db"), 0.0),
                    "device": str(srow.get("device") or ""),
                    "model": str(srow.get("model") or "campplus"),
                    "created_at": str(srow.get("created_at") or ""),
                })
            fs_out = []
            for srow in self.list_samples(pid, "face"):
                img_rel = _take(srow.get("img_path"), "face_img")
                emb_rel = _take(srow.get("emb_path"), "face_emb")
                fs_out.append({
                    "old_id": int(srow["id"]),
                    "img": img_rel,
                    "emb": emb_rel,
                    "quality": _zip_num(srow.get("quality"), 0.0),
                    "model": str(srow.get("model") or "") if emb_rel else "pending",
                    "created_at": str(srow.get("created_at") or ""),
                    "label": str(srow.get("label") or ""),
                })
            avatar_rel = _take(p.get("avatar"), "avatar")

            rels: set[str] = set()
            for srow in vs_out:
                if srow["emb"]:
                    rels.add(srow["emb"])
                if srow["wav"]:
                    rels.add(srow["wav"])
            for srow in fs_out:
                if srow["img"]:
                    rels.add(srow["img"])
                if srow["emb"]:
                    rels.add(srow["emb"])
            if avatar_rel:
                rels.add(avatar_rel)
            if root.is_dir():
                for sub in ("voice", "face"):
                    d = root / sub
                    if not d.is_dir():
                        continue
                    try:
                        items = list(d.iterdir())
                    except Exception:
                        items = []
                    for f in items:
                        if f.is_file() and not f.is_symlink():
                            rel = f"{sub}/{f.name}"
                            if _zip_allowed_rel(rel):
                                rels.add(rel)
                for f in root.glob("avatar.*"):
                    if f.is_file() and not f.is_symlink() and _zip_allowed_rel(f.name):
                        rels.add(f.name)
            for rel in sorted(rels):
                f = root / rel
                try:
                    ok = (f.is_file() and not f.is_symlink()
                          and f.resolve().is_relative_to(root))
                except Exception:
                    ok = False
                if not ok:
                    continue
                arc = f"data/profiles/{pid}/{rel}"
                if arc not in seen_arcs:
                    seen_arcs.add(arc)
                    file_jobs.append((pid, rel, f))

            manifest_profiles.append({
                "old_id": pid,
                "display_name": str(p.get("display_name") or ""),
                "aliases": list(p.get("aliases") or []),
                "gender": str(p.get("gender") or "?"),
                "birth": str(p.get("birth") or ""),
                "relation": str(p.get("relation") or ""),
                "note": str(p.get("note") or ""),
                "voice_binding": str(p.get("voice_binding") or ""),
                "enabled": bool(p.get("enabled", 1)),
                "created_at": str(p.get("created_at") or ""),
                "updated_at": str(p.get("updated_at") or ""),
                "avatar": avatar_rel,
                "voice_samples": vs_out,
                "face_samples": fs_out,
                "missing_files": missing[:50],
            })

        manifest = {
            "format": ZIP_FORMAT,
            "version": ZIP_VERSION,
            "app": "Assistant",
            "exported_at": _now(),
            "includes_events": False,
            "profile_count": len(manifest_profiles),
            "note": "仅含档案信息、声纹/人脸样本与向量、头像；不含识别历史(events)与档案目录外文件。",
            "profiles": manifest_profiles,
        }
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json",
                        json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"))
            for pid, rel, f in file_jobs:
                zf.writestr(f"data/profiles/{pid}/{rel}", f.read_bytes())
        return buf.getvalue()

    def import_zip(self, zip_bytes: bytes, *, max_entries: int | None = None,
                   max_total_bytes: int | None = None,
                   max_entry_bytes: int | None = None) -> dict:
        """导入档案包 zip：全部新建档案（新 id），不覆盖既有档案。

        重名固定规则：自动加「（导入）」/「（导入 2）」后缀。
        安全：先解到 `.dsh-dev/tmp/` 临时目录并校验每个条目；拒绝绝对路径、盘符、
        反斜杠、`..`/`.`、符号链接、加密条目、白名单外路径；条目数/单文件/总解压
        大小有上限；写进 PROFILES_DIR 前用 Path.is_relative_to(PROFILES_DIR) 复核。
        不联网。
        """
        import io
        import shutil
        import tempfile
        import zipfile
        import zlib

        max_entries = int(ZIP_MAX_ENTRIES if max_entries is None else max_entries)
        max_total_bytes = int(ZIP_MAX_TOTAL_BYTES if max_total_bytes is None else max_total_bytes)
        max_entry_bytes = int(ZIP_MAX_ENTRY_BYTES if max_entry_bytes is None else max_entry_bytes)

        data = bytes(zip_bytes or b"")
        if not data:
            raise ValueError("没收到 zip 文件内容")

        stage_parent = ROOT / ".dsh-dev" / "tmp"
        stage_parent_existed = stage_parent.is_dir()
        stage: Path | None = None

        try:
            try:
                zf = zipfile.ZipFile(io.BytesIO(data), "r")
            except zipfile.BadZipFile:
                raise ValueError("不是有效的 zip 文件（可能损坏或不是 zip）")

            with zf:
                infos = zf.infolist()
                if not infos:
                    raise ValueError("压缩包是空的")
                if len(infos) > max_entries:
                    raise ValueError(
                        f"压缩包里的文件太多（{len(infos)} 个，上限 {max_entries} 个）")

                parsed = []
                seen_names: set[str] = set()
                total_declared = 0
                for info in infos:
                    nm = info.filename
                    is_dir = info.is_dir()
                    key = nm.rstrip("/").lower()
                    if key in seen_names:
                        raise ValueError(f"压缩包里有重复的文件名：{nm}")
                    seen_names.add(key)
                    mode = (info.external_attr >> 16) & 0o170000
                    if mode == 0o120000:
                        raise ValueError(f"压缩包里含有符号链接，拒绝导入：{nm}")
                    if not is_dir and (info.flag_bits & 0x1):
                        raise ValueError(f"压缩包有密码保护，不支持导入：{nm}")
                    if info.file_size < 0:
                        raise ValueError(f"压缩包里的文件大小不合法：{nm}")
                    kind, old_id, rel = _zip_parse_member(nm, is_dir)
                    if kind == "dir":
                        parsed.append((info, kind, old_id, rel))
                        continue
                    if info.file_size > max_entry_bytes:
                        raise ValueError(
                            f"压缩包里的单个文件太大（{nm}，{info.file_size} 字节，"
                            f"上限 {max_entry_bytes} 字节）")
                    total_declared += info.file_size
                    if total_declared > max_total_bytes:
                        raise ValueError(
                            f"压缩包解压后太大（已声明 {total_declared} 字节，"
                            f"上限 {max_total_bytes} 字节）")
                    parsed.append((info, kind, old_id, rel))
                if sum(1 for x in parsed if x[1] == "manifest") != 1:
                    raise ValueError("压缩包里缺少 manifest.json")

                stage_parent.mkdir(parents=True, exist_ok=True)
                stage = Path(tempfile.mkdtemp(prefix="profiles-import-",
                                              dir=str(stage_parent)))
                stage_resolved = stage.resolve()
                stage_files: dict[tuple[str, str], Path] = {}
                manifest_stage: Path | None = None
                actual_total = 0

                for info, kind, old_id, rel in parsed:
                    if kind == "dir":
                        continue
                    if kind == "manifest":
                        rel_parts = ["manifest.json"]
                    else:
                        rel_parts = ["data", "profiles", old_id] + rel.split("/")
                    dest = stage_resolved.joinpath(*rel_parts)
                    if not dest.resolve().is_relative_to(stage_resolved):
                        raise ValueError(f"压缩包路径越界，拒绝解压：{info.filename}")
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    got = 0
                    try:
                        with zf.open(info, "r") as src, open(dest, "wb") as out:
                            while True:
                                chunk = src.read(65536)
                                if not chunk:
                                    break
                                got += len(chunk)
                                if got > max_entry_bytes:
                                    raise ValueError(
                                        f"压缩包里的单个文件解压后太大（{info.filename}，"
                                        f"上限 {max_entry_bytes} 字节）")
                                actual_total += len(chunk)
                                if actual_total > max_total_bytes:
                                    raise ValueError(
                                        f"压缩包解压后太大（超过上限 {max_total_bytes} 字节）")
                                out.write(chunk)
                    except (zipfile.BadZipFile, zlib.error, RuntimeError, NotImplementedError, EOFError) as e:
                        raise ValueError(f"压缩包已损坏或解压失败：{info.filename}") from e
                    if got != info.file_size:
                        raise ValueError(f"压缩包里的文件大小不一致：{info.filename}")
                    if kind == "manifest":
                        if got > ZIP_MAX_MANIFEST_BYTES:
                            raise ValueError(
                                f"manifest.json 太大（上限 {ZIP_MAX_MANIFEST_BYTES} 字节）")
                        manifest_stage = dest
                    else:
                        stage_files[(old_id, rel)] = dest

            if manifest_stage is None or not manifest_stage.is_file():
                raise ValueError("压缩包里缺少 manifest.json")
            try:
                manifest = json.loads(manifest_stage.read_bytes().decode("utf-8"))
            except Exception as e:
                raise ValueError(f"manifest.json 解析失败（{type(e).__name__}）")
            if not isinstance(manifest, dict):
                raise ValueError("manifest.json 格式不对（顶层必须是对象）")
            if manifest.get("format") != ZIP_FORMAT:
                raise ValueError("manifest.json 格式不对（不是 Assistant 档案包）")
            ver = manifest.get("version")
            if isinstance(ver, bool) or not isinstance(ver, int) or ver != ZIP_VERSION:
                raise ValueError(
                    f"档案包版本不支持（version={ver!r}，当前只支持 {ZIP_VERSION}）")
            raw_profiles = manifest.get("profiles")
            if not isinstance(raw_profiles, list):
                raise ValueError("manifest.json 格式不对（缺少 profiles 列表）")
            if not raw_profiles:
                raise ValueError("压缩包里没有可导入的档案")
            if len(raw_profiles) > ZIP_MAX_PROFILES:
                raise ValueError(
                    f"压缩包里的档案太多（{len(raw_profiles)} 个，上限 {ZIP_MAX_PROFILES} 个）")

            plans = []
            seen_old: set[str] = set()
            for idx, rp in enumerate(raw_profiles, start=1):
                if not isinstance(rp, dict):
                    raise ValueError(f"manifest.json 第 {idx} 个档案格式不对")
                old_id = str(rp.get("old_id") or "").strip()
                if not old_id.isdigit() or len(old_id) > 18:
                    raise ValueError(f"manifest.json 第 {idx} 个档案的 old_id 不合法")
                if old_id in seen_old:
                    raise ValueError(f"manifest.json 里 old_id 重复：{old_id}")
                seen_old.add(old_id)
                name = str(rp.get("display_name") or "").strip()
                if not name:
                    raise ValueError(f"manifest.json 第 {idx} 个档案没有名字")
                if len(name) > 120:
                    raise ValueError(f"manifest.json 第 {idx} 个档案名字太长（上限 120 字）")
                raw_aliases = rp.get("aliases")
                if raw_aliases is not None and not isinstance(raw_aliases, list):
                    raise ValueError(f"「{name}」的 aliases 格式不对")
                aliases: list[str] = []
                for a in (raw_aliases or []):
                    sa = str(a or "").strip()[:80]
                    if sa and sa not in aliases:
                        aliases.append(sa)
                    if len(aliases) >= 200:
                        break
                vs_in = rp.get("voice_samples")
                if vs_in is not None and not isinstance(vs_in, list):
                    raise ValueError(f"「{name}」的 voice_samples 格式不对")
                if len(vs_in or []) > 2000:
                    raise ValueError(f"「{name}」的声纹样本太多（上限 2000 段）")
                fs_in = rp.get("face_samples")
                if fs_in is not None and not isinstance(fs_in, list):
                    raise ValueError(f"「{name}」的 face_samples 格式不对")
                if len(fs_in or []) > 2000:
                    raise ValueError(f"「{name}」的人脸样本太多（上限 2000 张）")

                avatar_rel = _zip_safe_ref(rp.get("avatar"), old_id, "avatar")
                if avatar_rel and (old_id, avatar_rel) not in stage_files:
                    avatar_rel = ""

                voice_plan = []
                for vs in (vs_in or []):
                    if not isinstance(vs, dict):
                        raise ValueError(f"「{name}」的 voice_samples 里有格式不对的条目")
                    emb_rel = _zip_safe_ref(vs.get("emb"), old_id, "voice_emb")
                    wav_rel = _zip_safe_ref(vs.get("wav"), old_id, "voice_wav")
                    if emb_rel and (old_id, emb_rel) not in stage_files:
                        emb_rel = ""
                    if wav_rel and (old_id, wav_rel) not in stage_files:
                        wav_rel = ""
                    voice_plan.append({
                        "emb": emb_rel, "wav": wav_rel,
                        "dur_sec": _zip_num(vs.get("dur_sec"), 0.0),
                        "snr_db": _zip_num(vs.get("snr_db"), 0.0),
                        "device": str(vs.get("device") or "")[:120],
                        "model": str(vs.get("model") or "campplus")[:60],
                        "created_at": str(vs.get("created_at") or "")[:40],
                    })

                face_plan = []
                for fs in (fs_in or []):
                    if not isinstance(fs, dict):
                        raise ValueError(f"「{name}」的 face_samples 里有格式不对的条目")
                    img_rel = _zip_safe_ref(fs.get("img"), old_id, "face_img")
                    emb_rel = _zip_safe_ref(fs.get("emb"), old_id, "face_emb")
                    if img_rel and (old_id, img_rel) not in stage_files:
                        img_rel = ""
                    if emb_rel and (old_id, emb_rel) not in stage_files:
                        emb_rel = ""
                    face_plan.append({
                        "img": img_rel, "emb": emb_rel,
                        "quality": _zip_num(fs.get("quality"), 0.0),
                        "model": str(fs.get("model") or "")[:60],
                        "created_at": str(fs.get("created_at") or "")[:40],
                        "label": str(fs.get("label") or "")[:24],
                    })

                plans.append({
                    "old_id": old_id, "name": name, "aliases": aliases,
                    "gender": str(rp.get("gender") or "?")[:20],
                    "birth": str(rp.get("birth") or "")[:40],
                    "relation": str(rp.get("relation") or "")[:60],
                    "note": str(rp.get("note") or "")[:2000],
                    "voice_binding": str(rp.get("voice_binding") or "")[:200],
                    "enabled": 0 if rp.get("enabled") in (False, 0, "0", "false", "False") else 1,
                    "created_at": str(rp.get("created_at") or "")[:40],
                    "updated_at": str(rp.get("updated_at") or "")[:40],
                    "avatar": avatar_rel,
                    "voice": voice_plan,
                    "face": face_plan,
                })

            with self._lock:
                used_names = {str(p["display_name"]) for p in self.list_profiles()}
                renamed = []
                for pl in plans:
                    final_name, was_renamed = _zip_unique_name(pl["name"], used_names)
                    used_names.add(final_name)
                    pl["final_name"] = final_name
                    if was_renamed:
                        renamed.append({"old_id": pl["old_id"], "from": pl["name"],
                                        "to": final_name})

                prof_root = PROFILES_DIR.resolve()
                created_dirs: list[Path] = []
                imported: list[dict] = []
                warnings: list[str] = []
                voice_n = 0
                face_n = 0
                pending_faces = 0
                skipped = 0

                def warn(msg: str):
                    if len(warnings) < 100:
                        warnings.append(msg)

                con = self._conn()
                try:
                    con.execute("BEGIN IMMEDIATE")
                    for pl in plans:
                        now = _now()
                        cur = con.execute(
                            """INSERT INTO people(display_name, aliases_json, gender, birth,
                                                  relation, note, avatar, voice_binding,
                                                  enabled, created_at, updated_at)
                               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                            (pl["final_name"], json.dumps(pl["aliases"], ensure_ascii=False),
                             pl["gender"], pl["birth"], pl["relation"], pl["note"],
                             "", pl["voice_binding"], pl["enabled"],
                             pl["created_at"] or now, pl["updated_at"] or now))
                        new_id = int(cur.lastrowid)
                        target_raw = PROFILES_DIR / str(new_id)
                        if target_raw.exists():
                            raise ValueError(f"导入目标目录已存在（{new_id}），拒绝覆盖")
                        target_root = target_raw.resolve()
                        if not target_root.is_relative_to(prof_root):
                            raise ValueError("导入目标路径不在档案目录内，拒绝写入")
                        (target_root / "voice").mkdir(parents=True, exist_ok=True)
                        (target_root / "face").mkdir(parents=True, exist_ok=True)
                        created_dirs.append(target_root)

                        copied: set[str] = set()
                        old_files = [(rel, srcp) for (oid, rel), srcp in stage_files.items()
                                     if oid == pl["old_id"]]
                        for rel, srcp in sorted(old_files):
                            dest = (target_root / rel).resolve()
                            if (not dest.is_relative_to(prof_root)
                                    or not dest.is_relative_to(target_root)):
                                raise ValueError(f"导入路径越界，拒绝写入：{rel}")
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copyfile(srcp, dest)
                            copied.add(rel)

                        avatar_db = ""
                        if pl["avatar"] and pl["avatar"] in copied:
                            avatar_db = _rel_to_root(target_root / pl["avatar"])
                            con.execute("UPDATE people SET avatar=? WHERE id=?",
                                        (avatar_db, new_id))

                        v_n = 0
                        for vs in pl["voice"]:
                            if not vs["emb"] or vs["emb"] not in copied:
                                skipped += 1
                                warn(f"「{pl['final_name']}」有一段声纹缺少向量文件，已跳过")
                                continue
                            emb_db = _rel_to_root(target_root / vs["emb"])
                            wav_db = ""
                            if vs["wav"] and vs["wav"] in copied:
                                wav_db = _rel_to_root(target_root / vs["wav"])
                            con.execute(
                                """INSERT INTO voice_samples(person_id, wav_path, emb_path,
                                                             dur_sec, snr_db, device, model,
                                                             created_at)
                                   VALUES(?,?,?,?,?,?,?,?)""",
                                (new_id, wav_db, emb_db, vs["dur_sec"], vs["snr_db"],
                                 vs["device"], vs["model"] or "campplus",
                                 vs["created_at"] or now))
                            v_n += 1

                        f_n = 0
                        for fs in pl["face"]:
                            if not fs["img"] or fs["img"] not in copied:
                                skipped += 1
                                warn(f"「{pl['final_name']}」有一张照片缺少图片文件，已跳过")
                                continue
                            img_db = _rel_to_root(target_root / fs["img"])
                            if fs["emb"] and fs["emb"] in copied:
                                emb_db = _rel_to_root(target_root / fs["emb"])
                                fmodel = fs["model"] or "buffalo_l"
                                fquality = fs["quality"]
                            else:
                                emb_db = ""
                                fmodel = "pending"
                                fquality = 0.0
                                pending_faces += 1
                                warn(f"「{pl['final_name']}」有一张照片没有向量，已按「待提脸」"
                                     f"导入（档案页可点「重新提脸」）")
                            con.execute(
                                """INSERT INTO face_samples(person_id, img_path, emb_path,
                                                            quality, model, created_at, label)
                                   VALUES(?,?,?,?,?,?,?)""",
                                (new_id, img_db, emb_db, fquality, fmodel,
                                 fs["created_at"] or now, fs["label"]))
                            f_n += 1

                        voice_n += v_n
                        face_n += f_n
                        imported.append({"old_id": pl["old_id"], "new_id": new_id,
                                         "display_name": pl["final_name"]})
                    con.commit()
                except Exception as e:
                    try:
                        con.rollback()
                    except Exception:
                        pass
                    for d in created_dirs:
                        shutil.rmtree(d, ignore_errors=True)
                    if isinstance(e, ValueError):
                        raise
                    raise ValueError(f"导入失败：{type(e).__name__}: {e}") from e
                finally:
                    con.close()

            self._mat = None
            self._mat_stamp = 0.0
            return {
                "imported": len(imported),
                "renamed": renamed,
                "voice_samples": voice_n,
                "face_samples": face_n,
                "pending_faces": pending_faces,
                "skipped": skipped,
                "warnings": warnings,
                "profiles": imported,
            }
        finally:
            if stage is not None:
                shutil.rmtree(stage, ignore_errors=True)
            if not stage_parent_existed:
                try:
                    stage_parent.rmdir()
                except OSError:
                    pass

    # ---- 样本 ----
    def list_samples(self, pid: int, kind: str = "voice") -> list[dict]:
        table = "voice_samples" if kind == "voice" else "face_samples"
        with self._lock:
            con = self._conn()
            try:
                rows = con.execute(
                    f"SELECT * FROM {table} WHERE person_id=? ORDER BY id", (pid,)
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                con.close()

    def add_voice_sample(self, pid: int, audio_int16: np.ndarray,
                         device: str = "", save_wav: bool = True) -> dict:
        """加一段声纹样本；不合格抛 ValueError（原地退还原因）。"""
        a = np.asarray(audio_int16, dtype=np.int16)
        q = audio_quality(a)
        if q["dur_sec"] < 2.0:
            raise ValueError(f"这段只有 {q['dur_sec']:.1f} 秒，太短（至少 2 秒）")
        if q["rms_dbfs"] < -45:
            raise ValueError("这段几乎没有声音（太轻或静音）")
        if q["clipped"] > 0.02:
            raise ValueError("声音爆了（离麦克风太近），请离远一点重录")
        emb = embed_audio(a)
        if emb is None:
            raise ValueError("提取声纹失败（模型没加载起来）")

        d = self.person_dir(pid, "voice")
        stamp = time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time() * 1000) % 1000:03d}"
        emb_path = d / f"{stamp}.npy"
        np.save(emb_path, emb)
        wav_path = ""
        if save_wav:
            try:
                import soundfile as sf

                wav = d / f"{stamp}.wav"
                sf.write(str(wav), a, 16000, subtype="PCM_16")
                wav_path = str(wav.relative_to(ROOT))
            except Exception:
                wav_path = ""

        with self._lock:
            con = self._conn()
            try:
                cur = con.execute(
                    """INSERT INTO voice_samples(person_id, wav_path, emb_path, dur_sec,
                                                 snr_db, device, model, created_at)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (pid, wav_path, str(emb_path.relative_to(ROOT)), q["dur_sec"],
                     q["snr_db"], device, "campplus", _now()))
                sid = int(cur.lastrowid)
                con.commit()
            finally:
                con.close()
        self._mat_stamp = 0.0
        return {"id": sid, "quality": q, "emb_path": str(emb_path.relative_to(ROOT))}

    def delete_sample(self, kind: str, sid: int, purge_file: bool = True) -> bool:
        table = "voice_samples" if kind == "voice" else "face_samples"
        with self._lock:
            con = self._conn()
            try:
                row = con.execute(f"SELECT * FROM {table} WHERE id=?", (sid,)).fetchone()
                if not row:
                    return False
                cur = con.execute(f"DELETE FROM {table} WHERE id=?", (sid,))
                con.commit()
                ok = cur.rowcount > 0
            finally:
                con.close()
        if ok and purge_file:
            for key in ("emb_path", "wav_path", "img_path"):
                try:
                    rel = row[key] if key in row.keys() else ""
                except Exception:
                    rel = ""
                if rel:
                    try:
                        (ROOT / rel).unlink(missing_ok=True)
                    except Exception:
                        pass
        self._mat_stamp = 0.0
        return ok

    # ---- 匹配 ----
    def _load_matrix(self):
        """把所有声纹向量装进一个矩阵；文件有变化就重载。"""
        voice_dir = PROFILES_DIR
        stamp = 0.0
        try:
            for pid_dir in voice_dir.iterdir():
                if pid_dir.is_dir():
                    vd = pid_dir / "voice"
                    if vd.is_dir():
                        stamp = max(stamp, vd.stat().st_mtime)
        except Exception:
            pass
        if self._mat is not None and stamp and stamp <= self._mat_stamp:
            return self._mat

        vecs, pids, sids = [], [], []
        with self._lock:
            con = self._conn()
            try:
                rows = con.execute(
                    """SELECT v.id, v.person_id, v.emb_path FROM voice_samples v
                       JOIN people p ON p.id=v.person_id WHERE p.enabled=1"""
                ).fetchall()
            finally:
                con.close()
        for r in rows:
            try:
                vec = np.load(ROOT / r["emb_path"]).astype(np.float32).reshape(-1)
                n = float(np.linalg.norm(vec))
                if n > 1e-6:
                    vecs.append(vec / n)
                    pids.append(int(r["person_id"]))
                    sids.append(int(r["id"]))
            except Exception:
                continue
        self._mat = np.vstack(vecs) if vecs else None
        self._mat_ids = pids
        self._mat_sids = sids
        self._mat_stamp = stamp
        return self._mat

    def match_voice(self, emb: np.ndarray, min_sim: float = 0.45) -> dict:
        """返回 {person_id, name, sim, matched}；没超过门槛时 person_id 为 None。"""
        self._load_matrix()
        if self._mat is None or not len(self._mat):
            return {"person_id": None, "name": None, "sim": 0.0, "matched": False}
        v = np.asarray(emb, dtype=np.float32).reshape(-1)
        n = float(np.linalg.norm(v))
        if n <= 1e-6:
            return {"person_id": None, "name": None, "sim": 0.0, "matched": False}
        v = v / n
        sims = self._mat @ v
        i = int(np.argmax(sims))
        sim = float(sims[i])
        pid = self._mat_ids[i] if sim >= min_sim else None
        name = None
        if pid is not None:
            p = self.get(pid)
            name = p["display_name"] if p else None
        return {"person_id": pid, "name": name, "sim": round(sim, 3),
                "matched": pid is not None}

    def best_similarity_to(self, pid: int, emb: np.ndarray) -> float:
        """查重用：某个已有人和这段音频的最高相似度。"""
        rows = self.list_samples(pid, "voice")
        best = 0.0
        v = np.asarray(emb, dtype=np.float32).reshape(-1)
        n = float(np.linalg.norm(v))
        if n <= 1e-6 or not rows:
            return 0.0
        v = v / n
        for r in rows:
            try:
                e = np.load(ROOT / r["emb_path"]).astype(np.float32).reshape(-1)
                e = e / max(float(np.linalg.norm(e)), 1e-6)
                best = max(best, float(e @ v))
            except Exception:
                continue
        return round(best, 3)

    # ---- 头像：任何图片都行，只当门面，绝不参与识别 ----
    def set_avatar(self, pid: int, src_path: str = "", data: bytes = b"",
                   filename: str = "") -> dict:
        """设头像。图标、卡通、风景都收，不检测人脸、不抽向量。"""
        d = self.person_dir(pid)
        name = filename or (os.path.basename(src_path) if src_path else "")
        ext = os.path.splitext(name)[1].lower()
        blob = b""
        if src_path:
            src = Path(src_path)
            if not src.is_file():
                raise ValueError(f"找不到图片：{src_path}")
            blob = src.read_bytes()
        elif data:
            blob = data
        else:
            raise ValueError("既没有图片路径也没有图片内容")
        blob, ext = normalize_image(blob, ext or ".png")
        for old in d.glob("avatar.*"):            # 换头像时清掉旧文件，别留一堆
            try:
                old.unlink()
            except OSError:
                pass
        dst = d / f"avatar{ext}"
        dst.write_bytes(blob)
        rel = str(dst.relative_to(ROOT))
        self.update(pid, avatar=rel)
        return {"avatar": rel, "bytes": dst.stat().st_size}

    def clear_avatar(self, pid: int) -> bool:
        p = self.get(pid) or {}
        rel = p.get("avatar") or ""
        if rel:
            f = ROOT / rel
            try:
                if f.is_file():
                    f.unlink()
            except OSError:
                pass
        self.update(pid, avatar="")
        return True

    # ---- 人脸：检测 + 向量（注册用照片一律不做活体，否则静态图会被判成「假脸」） ----
    def add_face_image(self, pid: int, src_path: str = "", data: bytes = b"",
                       filename: str = "", require_face: bool = True,
                       label: str = "") -> dict:
        """存一张人脸图并当场抽向量。没检到人脸就退回（图片不落盘），让人改用头像。

        label：这张是哪个角度/部位（正面、左转、戴眼镜…），只做标注，不参与识别。
        """
        lab = (label or "").strip()[:24]
        d = self.person_dir(pid, "face")
        name = filename or (os.path.basename(src_path) if src_path else "")
        ext = os.path.splitext(name)[1].lower() or ".jpg"
        blob = b""
        if src_path:
            src = Path(src_path)
            if not src.is_file():
                raise ValueError(f"找不到图片：{src_path}")
            blob = src.read_bytes()
        elif data:
            blob = data
        else:
            raise ValueError("既没有图片路径也没有图片内容")

        faces, note = detect_faces(blob)
        if not faces and require_face:
            raise ValueError(note or "这张里没检测到人脸")
        blob, ext = normalize_image(blob, ext)     # ico/webp 转 png，浏览器才稳当

        stamp = time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time() * 1000) % 1000:03d}"
        dst = d / f"{stamp}{ext}"
        dst.write_bytes(blob)

        face = faces[0] if faces else None
        emb_rel, model, quality = "", "pending", 0.0
        if face is not None:
            emb_path = d / f"{stamp}.npy"
            np.save(emb_path, face["embedding"].astype(np.float32))
            emb_rel = str(emb_path.relative_to(ROOT))
            model = "buffalo_l"
            quality = round(float(face["det_score"]), 3)

        with self._lock:
            con = self._conn()
            try:
                cur = con.execute(
                    """INSERT INTO face_samples(person_id, img_path, emb_path, quality,
                                                model, created_at, label)
                       VALUES(?,?,?,?,?,?,?)""",
                    (pid, str(dst.relative_to(ROOT)), emb_rel, quality, model,
                     _now(), lab))
                sid = int(cur.lastrowid)
                con.commit()
            finally:
                con.close()
        return {"id": sid, "img_path": str(dst.relative_to(ROOT)),
                "emb_path": emb_rel, "model": model, "quality": quality,
                "faces": len(faces), "note": note, "label": lab}

    def extract_face(self, sid: int) -> dict:
        """给老照片补抽人脸向量（导入时还没抽的那种）。"""
        with self._lock:
            con = self._conn()
            try:
                row = con.execute("SELECT * FROM face_samples WHERE id=?", (sid,)).fetchone()
            finally:
                con.close()
        if not row:
            raise ValueError(f"没有这张照片（id={sid}）")
        img = ROOT / row["img_path"]
        if not img.is_file():
            raise ValueError("照片文件不见了")
        faces, note = detect_faces(img.read_bytes())
        if not faces:
            raise ValueError(note or "这张里没检测到人脸")
        face = faces[0]
        emb_path = img.parent / (img.stem + ".npy")
        np.save(emb_path, face["embedding"].astype(np.float32))
        rel = str(emb_path.relative_to(ROOT))
        with self._lock:
            con = self._conn()
            try:
                con.execute("UPDATE face_samples SET emb_path=?, quality=?, model=?"
                            " WHERE id=?",
                            (rel, round(float(face["det_score"]), 3), "buffalo_l", sid))
                con.commit()
            finally:
                con.close()
        return {"id": sid, "emb_path": rel, "model": "buffalo_l",
                "quality": round(float(face["det_score"]), 3), "faces": len(faces)}

    def match_face(self, emb: np.ndarray, min_sim: float = 0.45) -> dict:
        """拿一张脸跟库里所有已抽向量的人脸比，返回最像的那个（同一人取最高分）。"""
        v = np.asarray(emb, dtype=np.float32).reshape(-1)
        n = float(np.linalg.norm(v))
        if n <= 1e-6:
            return {"person_id": None, "name": None, "sim": 0.0, "matched": False}
        v = v / n
        best = {"person_id": None, "name": None, "sim": 0.0, "matched": False}
        rows = self.list_profiles()
        for p in rows:
            if not p.get("enabled", 1):
                continue
            for s in self.list_samples(p["id"], "face"):
                rel = s.get("emb_path") or ""
                if not rel:
                    continue
                try:
                    e = np.load(ROOT / rel).astype(np.float32).reshape(-1)
                except Exception:
                    continue
                e = e / max(float(np.linalg.norm(e)), 1e-6)
                sim = float(e @ v)
                if sim > best["sim"]:
                    best = {"person_id": p["id"], "name": p["display_name"],
                            "sim": round(sim, 3), "matched": sim >= min_sim}
        if best["person_id"] is not None and best["sim"] < min_sim:
            best["name_note"] = "最像的人也没过 0.45，按「认不出」处理"
        return best


    # ---- CSV 管理表 ----
    CSV_COLUMNS = ["id", "display_name", "aliases", "gender", "birth", "relation",
                   "note", "voice_n", "voice_files", "face_n", "face_files",
                   "avatar", "voice_binding", "enabled", "created_at", "updated_at"]

    CSV_HEAD_CN = {
        "id": "编号", "display_name": "显示名", "aliases": "别名", "gender": "性别",
        "birth": "生日", "relation": "关系", "note": "备注", "voice_n": "声纹段数",
        "voice_files": "声纹文件", "face_n": "照片张数", "face_files": "照片文件",
        "avatar": "头像", "voice_binding": "播报音色", "enabled": "启用",
        "created_at": "建档时间", "updated_at": "更新时间",
    }

    def export_csv(self) -> str:
        """导出成一张管理表（中文表头，Excel 直接能开）。"""
        import csv
        import io

        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow([self.CSV_HEAD_CN[c] for c in self.CSV_COLUMNS])
        for p in self.list_profiles():
            vs = self.list_samples(p["id"], "voice")
            fs = self.list_samples(p["id"], "face")
            w.writerow([
                p["id"], p["display_name"], "、".join(p.get("aliases") or []),
                p.get("gender") or "", p.get("birth") or "", p.get("relation") or "",
                p.get("note") or "", len(vs),
                " ; ".join(v["wav_path"] or v["emb_path"] for v in vs) if vs else "",
                len(fs), " ; ".join(f["img_path"] for f in fs if f.get("img_path")),
                p.get("avatar") or "", p.get("voice_binding") or "",
                "是" if p.get("enabled") else "否",
                p.get("created_at") or "", p.get("updated_at") or "",
            ])
        return buf.getvalue()

    def import_csv(self, text: str) -> dict:
        """导入管理表：按编号/显示名匹配，更新文字字段；声纹文件会真的抽向量；
        照片文件会真的复制进档案目录（向量留待以后补）。"""
        import csv
        import io

        rev = {v: k for k, v in self.CSV_HEAD_CN.items()}
        text = (text or "").lstrip("\ufeff")
        rows = list(csv.DictReader(io.StringIO(text)))
        res = {"created": 0, "updated": 0, "samples": 0, "images": 0,
               "skipped": 0, "errors": []}

        def cell(row, key):
            v = row.get(self.CSV_HEAD_CN[key])
            if v is None:
                v = row.get(key)          # 也接受英文表头
            return (v or "").strip()

        by_id = {p["id"]: p for p in self.list_profiles()}
        by_name = {p["display_name"]: p for p in self.list_profiles()}

        for i, row in enumerate(rows, start=2):        # 2 = 表头下一行
            try:
                name = cell(row, "display_name")
                pid_raw = cell(row, "id")
                if not name:
                    res["skipped"] += 1
                    continue
                pid = int(pid_raw) if pid_raw.isdigit() else 0
                person = by_id.get(pid) if pid else None
                if person is None:
                    person = by_name.get(name)

                fields = {
                    "aliases": [x.strip() for x in
                                cell(row, "aliases").replace(",", "、").split("、")
                                if x.strip()],
                    "gender": cell(row, "gender") or "?",
                    "birth": cell(row, "birth"),
                    "relation": cell(row, "relation"),
                    "note": cell(row, "note"),
                    "voice_binding": cell(row, "voice_binding"),
                }
                en = cell(row, "enabled")
                if en:
                    fields["enabled"] = 0 if en in ("否", "0", "false", "False") else 1

                if person is None:
                    person = self.create(name, **fields)
                    res["created"] += 1
                else:
                    # 名字为空/没变就别改名，避免 UNIQUE 冲突
                    upd = dict(fields)
                    if name != person["display_name"]:
                        upd["display_name"] = name
                    self.update(person["id"], **upd)
                    res["updated"] += 1
                pid = person["id"]

                # 声纹文件 → 真抽向量
                for path in [x.strip() for x in
                             cell(row, "voice_files").replace(";", "|").split("|")
                             if x.strip()]:
                    try:
                        self._import_voice_file(pid, path)
                        res["samples"] += 1
                    except Exception as e:
                        res["errors"].append(f"第{i}行 声纹 {path}: {e}")

                # 照片文件 → 复制进档案目录
                for path in [x.strip() for x in
                             cell(row, "face_files").replace(";", "|").split("|")
                             if x.strip()]:
                    try:
                        self.add_face_image(pid, src_path=path)
                        res["images"] += 1
                    except Exception as e:
                        res["errors"].append(f"第{i}行 照片 {path}: {e}")

                avatar = cell(row, "avatar")
                if avatar and os.path.isfile(avatar):
                    try:
                        self.set_avatar(pid, src_path=avatar)
                    except Exception as e:
                        res["errors"].append(f"第{i}行 头像: {e}")
            except Exception as e:
                res["skipped"] += 1
                res["errors"].append(f"第{i}行: {type(e).__name__}: {e}")
        self._mat_stamp = 0.0
        return res

    def _import_voice_file(self, pid: int, path: str) -> dict:
        """把磁盘上的 wav 当样本导进来（自动重采样到 16k）。"""
        import soundfile as sf

        p = Path(path)
        if not p.is_absolute():
            p = ROOT / path
        if not p.is_file():
            raise ValueError("文件不存在")
        a, sr = sf.read(str(p), dtype="float32", always_2d=True)
        mono = a[:, 0]
        if sr != 16000:
            n = int(len(mono) * 16000 / sr)
            idx = np.linspace(0, len(mono) - 1, n)
            mono = np.interp(idx, np.arange(len(mono)), mono).astype(np.float32)
        audio = np.clip(mono * 32767.0, -32768, 32767).astype(np.int16)
        return self.add_voice_sample(pid, audio, device="CSV 导入")

    # ---- 事件 ----
    def log_event(self, person_id, kind: str, sim: float, ok: bool = True):
        with self._lock:
            con = self._conn()
            try:
                con.execute(
                    "INSERT INTO events(person_id, kind, sim, ok, at) VALUES(?,?,?,?,?)",
                    (person_id, kind, float(sim), 1 if ok else 0, _now()))
                con.commit()
            except Exception:
                pass
            finally:
                con.close()

    def recent_events(self, limit: int = 50) -> list[dict]:
        with self._lock:
            con = self._conn()
            try:
                rows = con.execute(
                    """SELECT e.*, p.display_name FROM events e
                       LEFT JOIN people p ON p.id=e.person_id
                       ORDER BY e.id DESC LIMIT ?""", (limit,)).fetchall()
                return [dict(r) for r in rows]
            finally:
                con.close()

    # ---- 体检 ----
    STALE_DAYS = 90

    @staticmethod
    def _parse_seen_at(text: str):
        """解析 events.at；兼容带 T 的 ISO 写法。解析不了就返回 None（不误报 stale）。"""
        s = str(text or "").strip()
        if not s:
            return None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
            try:
                return datetime.strptime(s[:19], fmt)
            except ValueError:
                continue
        return None

    def health(self) -> dict:
        people = self.list_profiles()
        issues = []
        now = datetime.now()
        tts_reg = load_tts_registry()
        tts_engine = current_tts_engine(tts_reg)
        for p in people:
            pid = p["id"]
            name = p["display_name"]
            if p["voice_n"] < 2:
                issues.append({"person_id": pid, "name": name,
                               "kind": "samples_few",
                               "msg": f"声纹只有 {p['voice_n']} 段，建议补到 3 段以上",
                               "advice": "再补录 1–2 段 3–6 秒自然说话，别只念同一句。"})
            if not p.get("last_seen"):
                issues.append({"person_id": pid, "name": name,
                               "kind": "never_seen", "msg": "还没被认出来过",
                               "advice": "下次见到 TA 时看能不能认出；一直认不出就补录声纹或人脸。"})
            else:
                seen_dt = self._parse_seen_at(p.get("last_seen"))
                if seen_dt is not None:
                    days = int((now - seen_dt).total_seconds() // 86400)
                    if days >= self.STALE_DAYS:
                        issues.append({"person_id": pid, "name": name,
                                       "kind": "stale", "days": days,
                                       "msg": f"已经 {days} 天没被认出来了（≥{self.STALE_DAYS} 天）",
                                       "advice": "补录一段近期声音或几张近期照片；如果不再来往，可停用此档案。"})
            if p.get("face_n", 0) < 1:
                issues.append({"person_id": pid, "name": name,
                               "kind": "face_few",
                               "msg": "还没有人脸照片，摄像头认不出 TA",
                               "advice": "补 1–3 张不同角度的正脸（可用「引导录制」）。"})
            # 声纹样本全来自同一个麦克风/设备：换个环境容易认不出，建议补录
            try:
                vs = self.list_samples(pid, "voice")
            except Exception:
                vs = []
            devs = [str(s.get("device") or "").strip() for s in vs]
            if len(devs) >= 2 and devs[0] and len(set(devs)) == 1:
                issues.append({"person_id": pid, "name": name,
                               "kind": "same_device", "device": devs[0],
                               "samples": len(devs),
                               "msg": f"声纹样本全来自同一个麦克风/设备（{devs[0]}，共 {len(devs)} 段）",
                               "advice": "换个麦克风或房间补录 1–2 段，避免只认这一个设备的声音。"})
            # C2d：绑定的播报音色属于别的引擎 / 未知 / 缺件 → 当前引擎播不了。
            # 只提醒，绝不改绑定；清空绑定即走全局默认音色，不算问题。
            vb = str(p.get("voice_binding") or "").strip()
            if vb:
                why = voice_binding_problem(vb, tts_engine, tts_reg)
                if why:
                    eng_label = str((((tts_reg.get("engines") or {}).get(tts_engine)
                                      or {}).get("label")) or tts_engine or "未配置")
                    issues.append({
                        "person_id": pid, "name": name,
                        "kind": "voice_binding_unplayable",
                        "voice_binding": vb,
                        "engine": tts_engine,
                        "msg": (f"绑定的播报音色「{vb}」在当前引擎「{eng_label}」播不了"
                                f"（{why}）"),
                        "advice": ("到档案详情把「播报音色」改成当前引擎可用的音色，"
                                   "或清空改用默认音色；体检只提示，不会改你的绑定。"),
                    })
        # 两两相似度（样本级），找可能的重复建档
        dups = []
        try:
            self._load_matrix()
            if self._mat is not None and len(self._mat) > 1:
                sims = self._mat @ self._mat.T
                for i in range(len(sims)):
                    for j in range(i + 1, len(sims)):
                        if self._mat_ids[i] != self._mat_ids[j] and sims[i][j] >= 0.65:
                            dups.append({"a": self._mat_ids[i], "b": self._mat_ids[j],
                                         "sim": round(float(sims[i][j]), 3)})
        except Exception:
            pass
        seen = set()
        for d in dups:
            key = tuple(sorted((d["a"], d["b"])))
            if key in seen:
                continue
            seen.add(key)
            issues.append({"kind": "duplicate",
                           "name": f"档案 {d['a']} 和 {d['b']}",
                           "msg": f"档案 {d['a']} 和 {d['b']} 的声音很像（{d['sim']}），可能是同一个人",
                           "advice": "核对两人是否同一个人；是的话在档案详情点「合并到…」把重复档案并进来，别同时启用。"})
        # 照片里还没抽人脸向量的（导进来的老照片、或当初没人脸）
        pending = []
        for p in people:
            for s in self.list_samples(p["id"], "face"):
                if not (s.get("emb_path") or ""):
                    pending.append({"person_id": p["id"], "name": p["display_name"],
                                    "sid": s["id"], "img": s.get("img_path", "")})
        for s in pending:
            issues.append({"kind": "face_pending", "person_id": s["person_id"],
                           "name": s["name"], "sid": s["sid"],
                           "msg": f"「{s['name']}」有张照片还没抽人脸向量（{s['img'].split('/')[-1]}），"
                                  f"识别时用不上；可点「重新提脸」，不是人脸就删掉",
                           "advice": "点「重新提脸」补向量；不是人脸就删掉。"})
        return {"profiles": len(people),
                "samples": int(self._mat.shape[0]) if self._mat is not None else 0,
                "faces": sum(p.get("face_n", 0) for p in people),
                "pending_faces": len(pending),
                "face_model": face_status(),
                "tts_engine": tts_engine,
                "issues": issues}


# ---------------------------------------------------------------- 单例

_store: ProfileStore | None = None
_store_lock = threading.Lock()


def get_profile_store() -> ProfileStore:
    global _store
    with _store_lock:
        if _store is None:
            _store = ProfileStore()
        return _store
