# -*- coding: utf-8 -*-
"""把档案库导出成手机能直接读的两份白名单。

口径（必须和手机一致）：
- 人脸：整帧**非等比拉伸**到 640×640 → det_500m 检测 → 取最大脸 →
  从**拉伸后的画布**裁 bbox → resize 112×112 → RGB、(x-127.5)/128 →
  w600k_mbf → 512 维 → L2。
- 声纹：voice_samples 的 192 维 .npy 直搬 → 每人逐条 L2 → 平均 → 再 L2。

输出格式：顶层数组，每项恰好 {"name": str, "embedding": [float...]}；
人脸 512 维、声纹 192 维。维度不对直接抛中文错误，不静默丢。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import numpy as np

try:
    import cv2
except Exception as exc:  # pragma: no cover
    raise SystemExit(f"缺少 opencv（cv2），无法导出人脸白名单：{exc}")

try:
    import onnxruntime as ort
except Exception as exc:  # pragma: no cover
    raise SystemExit(f"缺少 onnxruntime，无法导出人脸白名单：{exc}")

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "profiles" / "profiles.db"
MODEL_DIR = ROOT / "CV" / "models" / "cheetah_s"
DET_MODEL = MODEL_DIR / "det_500m.onnx"
REC_MODEL = MODEL_DIR / "w600k_mbf.onnx"
MANIFEST = MODEL_DIR / "manifest.json"
DEFAULT_OUT_DIR = ROOT / "data" / "phone"

VOICE_DIM = 192
FACE_DIM = 512
DET_SIZE = 640
FACE_SIZE = 112
SCORE_THRESHOLD = 0.5
NMS_THRESHOLD = 0.4
MAX_FACES = 20


class WhitelistError(RuntimeError):
    pass


def _norm(vec: np.ndarray) -> np.ndarray:
    arr = np.asarray(vec, dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(arr))
    if not np.isfinite(n) or n <= 1e-12:
        raise WhitelistError("向量全是 0 / 数值异常，无法归一化")
    return (arr / n).astype(np.float32)


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_model_hashes(model_dir: Path = MODEL_DIR) -> list[str]:
    """按 cheetah_s/manifest.json 校验两个 onnx；返回中文告警列表（空=都对）。"""
    warnings: list[str] = []
    manifest_path = model_dir / "manifest.json"
    if not manifest_path.is_file():
        return [f"模型清单不存在：{manifest_path}"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return [f"模型清单读不了：{type(exc).__name__}: {exc}"]
    tasks = manifest.get("tasks") or {}
    for key, filename in (("detection", "det_500m.onnx"),
                          ("recognition", "w600k_mbf.onnx")):
        task = tasks.get(key) or {}
        expected = str(task.get("sha256") or "").strip().lower()
        target = model_dir / filename
        if not target.is_file():
            warnings.append(f"{filename} 不存在（{target}）")
            continue
        actual = sha256_file(target)
        if expected and actual != expected:
            warnings.append(
                f"{filename} 的 sha256 对不上：本机 {actual[:16]}…，"
                f"清单 {expected[:16]}…（继续导出，但手机可能认不准）")
    return warnings


def _read_db(db_path: Path) -> tuple[list[tuple], list[tuple], list[tuple]]:
    if not db_path.is_file():
        raise WhitelistError(f"档案库不存在：{db_path}")
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro&immutable=1"
    try:
        con = sqlite3.connect(uri, uri=True, timeout=3.0)
    except sqlite3.OperationalError as exc:
        raise WhitelistError(
            f"打不开档案库（可能正被别的程序占着/路径不对）：{db_path}（{exc}）") from exc
    try:
        people = con.execute(
            "SELECT id, display_name, aliases_json, enabled FROM people"
            " WHERE enabled=1 ORDER BY id"
        ).fetchall()
        voices = con.execute(
            "SELECT person_id, emb_path FROM voice_samples ORDER BY id"
        ).fetchall()
        faces = con.execute(
            "SELECT person_id, img_path FROM face_samples ORDER BY id"
        ).fetchall()
        return people, voices, faces
    except sqlite3.OperationalError as exc:
        raise WhitelistError(f"档案库表结构不对/读不了：{exc}") from exc
    finally:
        con.close()


def _resolve_project_path(raw: str) -> Path:
    text = str(raw or "").strip()
    if not text:
        return Path("")
    p = Path(text.replace("\\", "/"))
    return p if p.is_absolute() else (ROOT / p)

def read_image(path: Path) -> np.ndarray | None:
    try:
        data = np.fromfile(str(path), dtype=np.uint8)
    except Exception:
        return None
    if data.size == 0:
        return None
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


def _nms(faces: list[tuple[float, float, float, float, float]]) -> list[tuple[float, float, float, float, float]]:
    if not faces:
        return []
    boxes = np.array([[f[1], f[2], f[3], f[4]] for f in faces], dtype=np.float32)
    scores = np.array([f[0] for f in faces], dtype=np.float32)
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if len(keep) >= MAX_FACES:
            break
        xx1 = np.maximum(boxes[i, 0], boxes[order[1:], 0])
        yy1 = np.maximum(boxes[i, 1], boxes[order[1:], 1])
        xx2 = np.minimum(boxes[i, 2], boxes[order[1:], 2])
        yy2 = np.minimum(boxes[i, 3], boxes[order[1:], 3])
        w = np.maximum(0.0, xx2 - xx1)
        h = np.maximum(0.0, yy2 - yy1)
        inter = w * h
        area_i = ((boxes[i, 2] - boxes[i, 0]) *
                  (boxes[i, 3] - boxes[i, 1]))
        area_o = ((boxes[order[1:], 2] - boxes[order[1:], 0]) *
                  (boxes[order[1:], 3] - boxes[order[1:], 1]))
        iou = inter / (area_i + area_o - inter + 1e-6)
        inds = np.where(iou <= NMS_THRESHOLD)[0]
        order = order[inds + 1]
    return [faces[i] for i in keep]


class ScrfdDetector:
    """det_500m 的 CPU 推理 + SCRFD 解码（距离式，和手机同款几何）。"""

    def __init__(self, model_path: Path = DET_MODEL):
        if not model_path.is_file():
            raise WhitelistError(f"人脸检测模型不存在：{model_path}")
        try:
            self.session = ort.InferenceSession(str(model_path),
                                                providers=["CPUExecutionProvider"])
        except Exception as exc:
            raise WhitelistError(f"加载人脸检测模型失败：{type(exc).__name__}: {exc}") from exc
        self.input_name = self.session.get_inputs()[0].name

    def detect(self, canvas: np.ndarray) -> list[tuple[float, float, float, float, float]]:
        rgb = canvas[:, :, ::-1].astype(np.float32)
        blob = (rgb - 127.5) / 128.0
        blob = np.transpose(blob, (2, 0, 1))[None, ...]
        try:
            outs = self.session.run(None, {self.input_name: blob})
        except Exception as exc:
            raise WhitelistError(f"人脸检测推理失败：{type(exc).__name__}: {exc}") from exc

        groups: dict[int, dict[int, np.ndarray]] = {}
        for out in outs:
            arr = np.asarray(out)
            if arr.ndim == 3:
                arr = arr[0]
            if arr.ndim != 2:
                continue
            rows, cols = arr.shape
            if cols not in (1, 4):
                continue
            half = rows // 2
            grid = int(round(half ** 0.5))
            if grid <= 0:
                continue
            stride = max(1, DET_SIZE // grid)
            groups.setdefault(stride, {})[cols] = arr

        faces: list[tuple[float, float, float, float, float]] = []
        for stride, group in groups.items():
            scores = group.get(1)
            boxes = group.get(4)
            if scores is None or boxes is None:
                continue
            scores = scores.reshape(-1)
            boxes = boxes.reshape(-1)
            grid = max(1, DET_SIZE // stride)
            locs = grid * grid
            rows = boxes.size // 4
            if rows < locs:
                continue
            anchors_per_loc = max(1, rows // locs)
            for loc in range(locs):
                gx = loc % grid
                gy = loc // grid
                cx = float(gx * stride)
                cy = float(gy * stride)
                for a in range(anchors_per_loc):
                    idx = loc * anchors_per_loc + a
                    if idx >= scores.size or idx * 4 + 3 >= boxes.size:
                        continue
                    score = float(scores[idx])
                    if score < SCORE_THRESHOLD:
                        continue
                    d0, d1, d2, d3 = (float(boxes[idx * 4 + k]) * stride
                                      for k in range(4))
                    faces.append((score, cx - d0, cy - d1, cx + d2, cy + d3))
        return _nms(faces)

    def largest(self, img_bgr: np.ndarray) -> tuple[np.ndarray, tuple[int, int, int, int], float] | None:
        canvas = cv2.resize(img_bgr, (DET_SIZE, DET_SIZE),
                            interpolation=cv2.INTER_LINEAR)
        faces = self.detect(canvas)
        if not faces:
            return None
        face = max(faces, key=lambda f: max(0.0, f[3] - f[1]) * max(0.0, f[4] - f[2]))
        score, fx1, fy1, fx2, fy2 = face
        x1 = int(min(max(0.0, fx1), 639.0))
        y1 = int(min(max(0.0, fy1), 639.0))
        x2 = int(min(max(float(x1 + 8), fx2), 640.0))
        y2 = int(min(max(float(y1 + 8), fy2), 640.0))
        if x2 - x1 < 8 or y2 - y1 < 8:
            return None
        return canvas, (x1, y1, x2, y2), score


class FaceEmbedder:
    def __init__(self, det_model: Path = DET_MODEL, rec_model: Path = REC_MODEL):
        if not rec_model.is_file():
            raise WhitelistError(f"人脸识别模型不存在：{rec_model}")
        self.detector = ScrfdDetector(det_model)
        try:
            self.rec = ort.InferenceSession(str(rec_model),
                                            providers=["CPUExecutionProvider"])
        except Exception as exc:
            raise WhitelistError(f"加载人脸识别模型失败：{type(exc).__name__}: {exc}") from exc
        self.rec_input = self.rec.get_inputs()[0].name

    def embed_image(self, path: Path) -> np.ndarray | None:
        img = read_image(path)
        if img is None or img.size == 0:
            return None
        found = self.detector.largest(img)
        if found is None:
            return None
        canvas, (x1, y1, x2, y2), _score = found
        crop = canvas[y1:y2, x1:x2]
        if crop.size == 0:
            return None
        crop = cv2.resize(crop, (FACE_SIZE, FACE_SIZE),
                          interpolation=cv2.INTER_LINEAR)
        rgb = crop[:, :, ::-1].astype(np.float32)
        blob = (rgb - 127.5) / 128.0
        blob = np.transpose(blob, (2, 0, 1))[None, ...]
        try:
            out = self.rec.run(None, {self.rec_input: blob})[0]
        except Exception as exc:
            raise WhitelistError(f"人脸识别推理失败：{type(exc).__name__}: {exc}") from exc
        return _norm(np.asarray(out).reshape(-1))

def _rounded(vec: np.ndarray) -> list[float]:
    out: list[float] = []
    for value in np.asarray(vec, dtype=np.float32).reshape(-1):
        x = float(value)
        if abs(x) < 5e-7:
            x = 0.0
        out.append(round(x, 6))
    return out


def _write_json_array(path: Path, entries: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(entries, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes((text + "\n").encode("utf-8"))
    os.replace(tmp, path)


def validate_whitelist(path: Path, dim: int, expected_people: int | None = None) -> list[dict[str, Any]]:
    """按手机端解析器能接受的格式检查；不合格直接抛中文错误。"""
    try:
        data = json.loads(path.read_bytes().decode("utf-8"))
    except Exception as exc:
        raise WhitelistError(f"{path.name} 不是合法 JSON：{exc}") from exc
    if not isinstance(data, list):
        raise WhitelistError(f"{path.name} 顶层必须是数组（手机只认 JSONArray）")
    if expected_people is not None and len(data) != expected_people:
        raise WhitelistError(
            f"{path.name} 有 {len(data)} 人，但 people 里 enabled=1 的有 "
            f"{expected_people} 人")
    for i, item in enumerate(data):
        if not isinstance(item, dict) or set(item.keys()) != {"name", "embedding"}:
            raise WhitelistError(
                f"{path.name} 第 {i + 1} 项必须恰好是 {{name, embedding}}")
        if not isinstance(item["name"], str) or not item["name"].strip():
            raise WhitelistError(f"{path.name} 第 {i + 1} 项的名字为空")
        emb = item["embedding"]
        if not isinstance(emb, list) or len(emb) != dim:
            got = len(emb) if isinstance(emb, list) else type(emb).__name__
            raise WhitelistError(
                f"{path.name} 第 {i + 1} 项维度是 {got}，手机要求恰好 {dim}")
        norm = float(np.linalg.norm(np.asarray(emb, dtype=np.float32)))
        if abs(norm - 1.0) >= 1e-4:
            raise WhitelistError(
                f"{path.name} 第 {i + 1} 项 L2={norm:.6f}，没有归一化")
    return data


def build_whitelists(db_path: str | Path = DB_PATH,
                     out_dir: str | Path = DEFAULT_OUT_DIR,
                     name_override: str = "",
                     model_dir: str | Path = MODEL_DIR,
                     verify_hashes: bool = True) -> dict[str, Any]:
    db_path = Path(db_path)
    out_dir = Path(out_dir)
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        # 某些受控环境写不了 data/；默认目录才退到 phone_data，显式 --out 仍按用户指定
        if out_dir.resolve() == DEFAULT_OUT_DIR.resolve():
            fallback = ROOT / "phone_data"
            fallback.mkdir(parents=True, exist_ok=True)
            print(f"[白名单] 提示：{out_dir} 不可写（{exc}），改用 {fallback}")
            out_dir = fallback
        else:
            raise WhitelistError(f"输出目录不可写：{out_dir}（{exc}）") from exc
    model_dir = Path(model_dir)
    warnings: list[str] = []
    if verify_hashes:
        warnings.extend(verify_model_hashes(model_dir))
        for line in warnings:
            print(f"[白名单] 警告：{line}")

    people, voice_rows, face_rows = _read_db(db_path)
    if not people:
        raise WhitelistError("档案库里没有 enabled=1 的人，白名单会是空的")
    if name_override and len(people) != 1:
        raise WhitelistError(
            "--name 只能在一个人的时候用；现在档案库有多个人，请删掉 --name")

    voices_by_person: dict[int, list[Path]] = {}
    for person_id, emb_path in voice_rows:
        try:
            pid = int(person_id)
        except Exception:
            continue
        p = _resolve_project_path(emb_path)
        if str(emb_path or "").strip():
            voices_by_person.setdefault(pid, []).append(p)
    faces_by_person: dict[int, list[Path]] = {}
    for person_id, img_path in face_rows:
        try:
            pid = int(person_id)
        except Exception:
            continue
        p = _resolve_project_path(img_path)
        if str(img_path or "").strip():
            faces_by_person.setdefault(pid, []).append(p)

    embedder = FaceEmbedder(model_dir / "det_500m.onnx",
                            model_dir / "w600k_mbf.onnx")
    voice_entries: list[dict[str, Any]] = []
    face_entries: list[dict[str, Any]] = []

    for person in people:
        pid = int(person[0])
        display = str(person[1] or "").strip()
        name = (name_override.strip() or display)
        if not name:
            raise WhitelistError(f"档案 id={pid} 没有显示名")

        voice_paths = voices_by_person.get(pid, [])
        if not voice_paths:
            raise WhitelistError(f"「{name}」没有声纹样本，无法生成声纹白名单")
        vectors: list[np.ndarray] = []
        for path in voice_paths:
            if not path.is_file():
                raise WhitelistError(f"声纹文件不存在：{path}")
            try:
                arr = np.load(str(path), allow_pickle=False)
            except Exception as exc:
                raise WhitelistError(f"声纹文件读不了：{path}（{exc}）") from exc
            flat = np.asarray(arr, dtype=np.float32).reshape(-1)
            if flat.size != VOICE_DIM:
                raise WhitelistError(
                    f"声纹维度不对：{path.name} 是 {flat.size} 维，应为 {VOICE_DIM}")
            vectors.append(_norm(flat))
        mean = np.mean(np.stack(vectors, axis=0), axis=0)
        voice_entries.append({"name": name, "embedding": _rounded(_norm(mean))})

        face_paths = faces_by_person.get(pid, [])
        if not face_paths:
            raise WhitelistError(f"「{name}」没有人脸样本，无法生成人脸白名单")
        face_vectors: list[np.ndarray] = []
        for path in face_paths:
            if not path.is_file():
                raise WhitelistError(f"人脸图片不存在：{path}")
            emb = embedder.embed_image(path)
            if emb is None:
                print(f"[白名单] 警告：这张图没检出人脸，跳过：{path}")
                continue
            if emb.size != FACE_DIM:
                raise WhitelistError(
                    f"人脸维度不对：{path.name} 得到 {emb.size} 维，应为 {FACE_DIM}")
            face_vectors.append(emb)
        if not face_vectors:
            raise WhitelistError(f"「{name}」的 {len(face_paths)} 张人脸都没检出脸")
        face_mean = np.mean(np.stack(face_vectors, axis=0), axis=0)
        face_entries.append({"name": name, "embedding": _rounded(_norm(face_mean))})

    voice_path = out_dir / "voice_whitelist.json"
    face_path = out_dir / "face_whitelist.json"
    _write_json_array(voice_path, voice_entries)
    _write_json_array(face_path, face_entries)
    validate_whitelist(voice_path, VOICE_DIM, expected_people=len(people))
    validate_whitelist(face_path, FACE_DIM, expected_people=len(people))
    print(f"[白名单] 白名单 {len(people)} 人（人脸 {len(face_entries)} / "
          f"声纹 {len(voice_entries)}）")
    print(f"[白名单] 已写出：{voice_path}（{voice_path.stat().st_size} 字节）")
    print(f"[白名单] 已写出：{face_path}（{face_path.stat().st_size} 字节）")
    return {
        "people": len(people),
        "faces": len(face_entries),
        "voices": len(voice_entries),
        "voice_path": str(voice_path),
        "face_path": str(face_path),
        "warnings": warnings,
    }

def _find_adb() -> str | None:
    found = shutil.which('adb')
    if found:
        return found
    candidates = [
        Path(os.environ.get('LOCALAPPDATA', '')) / 'Android' / 'Sdk' / 'platform-tools' / 'adb.exe',
        Path('C:/Android/platform-tools/adb.exe'),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def push_to_phone(out_dir: str | Path = DEFAULT_OUT_DIR, adb: str | None = None) -> bool:
    '''把两份白名单推进 MU 的私有目录；失败给手机端手动步骤。'''
    out_dir = Path(out_dir)
    voice_path = out_dir / 'voice_whitelist.json'
    face_path = out_dir / 'face_whitelist.json'
    for path in (voice_path, face_path):
        if not path.is_file():
            print(f'[白名单] 推送失败：{path} 不存在，先跑 --export')
            return False
    adb = adb or _find_adb()
    if not adb:
        print('[白名单] 没找到 adb。手动步骤：')
        print('  1) 把 data/phone/voice_whitelist.json 和 face_whitelist.json 拷到手机')
        print('  2) 在手机 MU 的「白名单」页面导入这两个文件')
        return False
    remote_dir = '/sdcard/Android/data/com.mumu.collector/files'
    ok = True
    for path in (voice_path, face_path):
        remote = f'{remote_dir}/{path.name}'
        commands = [
            [adb, 'shell', 'mkdir', '-p', remote_dir],
            [adb, 'push', str(path), remote],
            [adb, 'shell', 'run-as', 'com.mumu.collector', 'cp', remote, f'files/{path.name}'],
        ]
        for cmd in commands:
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True,
                                      timeout=30, encoding='utf-8', errors='replace')
            except Exception as exc:
                print(f'[白名单] 执行失败：{" ".join(cmd)}（{exc}）')
                ok = False
                break
            if proc.returncode != 0:
                print(f'[白名单] 执行失败：{" ".join(cmd)}')
                print((proc.stderr or proc.stdout or '').strip()[:400])
                ok = False
                break
        if not ok:
            break
    if ok:
        print('[白名单] 已推送到手机（MU → 白名单 里刷新可见）')
    else:
        print('[白名单] 自动推送失败。手动步骤：')
        print('  1) 把 data/phone/voice_whitelist.json 和 face_whitelist.json 拷到手机')
        print('  2) 在手机 MU 的「白名单」页面导入这两个文件')
    return ok

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='从档案库导出手机白名单')
    parser.add_argument('--export', action='store_true',
                        help='导出 voice_whitelist.json / face_whitelist.json')
    parser.add_argument('--db', default=str(DB_PATH), help='profiles.db 路径')
    parser.add_argument('--out', default=str(DEFAULT_OUT_DIR), help='输出目录')
    parser.add_argument('--name', default='', help='覆盖名字（仅一个人时可用）')
    parser.add_argument('--push', action='store_true', help='导出后 adb 推送到手机')
    parser.add_argument('--no-hash-check', action='store_true',
                        help='跳过两个 onnx 的 sha256 校验')
    args = parser.parse_args(argv)

    if not args.export and not args.push:
        parser.print_help()
        return 0
    try:
        result = build_whitelists(
            db_path=args.db,
            out_dir=args.out,
            name_override=args.name,
            verify_hashes=not args.no_hash_check,
        )
    except WhitelistError as exc:
        print(f'[白名单] 失败：{exc}')
        return 1
    except Exception as exc:
        print(f'[白名单] 意外失败：{type(exc).__name__}: {exc}')
        return 1
    if args.push:
        if not push_to_phone(args.out):
            return 1
    print(f'[白名单] 完成：{result["people"]} 人')
    return 0


if __name__ == '__main__':
    sys.exit(main())
