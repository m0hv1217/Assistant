#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
clean_cache.py —— 一键清理缓存（不会碰持久数据与模型）

新版目录约定（2026-10-22 起）：
    config/                     配置（绝不清理）
    data/cv_data/persistent/    人脸库、向量   （绝不清理）
    data/cv_data/cache/         截图、临时帧   （清理）
    data/asr_data/persistent/   声纹库、向量   （绝不清理）
    data/asr_data/cache/        临时音频       （清理）
    data/tts_data/cache/        播报 wav       （清理）
    data/logs/                  各服务日志     （清理）
    data/sample_backups/        样本备份       （绝不清理）
    data/model_backups/         模型备份       （绝不清理）

用法：
    python clean_cache.py                 # 默认只预览（安全）
    python clean_cache.py --yes           # 真删
    python clean_cache.py --yes --keep-days 3   # 只删 3 天前的
    python clean_cache.py --only tts logs # 只清指定类别
    python clean_cache.py --yes --only pycache  # 只清 __pycache__
"""

from __future__ import annotations

import argparse
import shutil
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"

# 类别 → 要清理的根目录
CACHE_ROOTS: dict[str, list[Path]] = {
    "cv": [DATA / "cv_data" / "cache"],
    "asr": [DATA / "asr_data" / "cache"],
    "tts": [DATA / "tts_data" / "cache"],
    "logs": [DATA / "logs"],
}

# 递归匹配的缓存目录名（全项目，除保护区）
PYCACHE_DIR_NAMES = {
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".ipynb_checkpoints", ".hypothesis", "htmlcov", ".tox", ".nox",
}
PYCACHE_SUFFIXES = {".pyc", ".pyo", ".pyd"}

# ---- 保护区（任何情况下都不删）----
PROTECTED_DIRS = [
    ROOT / "config",
    ROOT / "dist",
    ROOT / ".dsh-dev",
    ROOT / ".dsh-meow",
    ROOT / "models",
    DATA / "sample_backups",
    DATA / "model_backups",
]
PROTECTED_SUBTREES = [
    DATA / "cv_data" / "persistent",
    DATA / "asr_data" / "persistent",
]
PROTECTED_FILES = [
    ROOT / "config" / "active_models.json",
    ROOT / "config" / "model_registry.json",
]

# 旧目录（如果还残留，只提醒不删——里面可能有人脸/声纹数据）
LEGACY_DIRS = [ROOT / "CV" / "data", ROOT / "ASR" / "data",
               ROOT / "logs", DATA / "tts"]


def _norm(p: Path) -> Path:
    try:
        return p.resolve()
    except OSError:
        return p


def is_protected(p: Path) -> bool:
    rp = _norm(p)
    for d in PROTECTED_DIRS + PROTECTED_SUBTREES:
        rd = _norm(d)
        if rp == rd or rd in rp.parents:
            return True
    for f in PROTECTED_FILES:
        if rp == _norm(f):
            return True
    return False


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.0f}B"


def scan_category(name: str, keep_days: float) -> tuple[list[Path], int]:
    """返回 (待删文件列表, 总字节)"""
    files: list[Path] = []
    cutoff = (time.time() - keep_days * 86400) if keep_days > 0 else None
    for root in CACHE_ROOTS.get(name, []):
        if not root.exists():
            continue
        for p in root.rglob("*"):
            if not p.is_file() or is_protected(p):
                continue
            if cutoff is not None and p.stat().st_mtime >= cutoff:
                continue
            files.append(p)
    return files, sum(p.stat().st_size for p in files)


def scan_pycache(keep_days: float) -> tuple[list[Path], list[Path], int]:
    """扫描 __pycache__ 等目录 + 编译产物；返回 (目录, 文件, 字节)"""
    dirs: list[Path] = []
    files: list[Path] = []
    cutoff = (time.time() - keep_days * 86400) if keep_days > 0 else None
    skip_roots = [ROOT / ".dsh-dev", ROOT / ".dsh-meow", ROOT / "dist"]
    for p in ROOT.rglob("*"):
        rp = _norm(p)
        if any(_norm(s) in rp.parents or rp == _norm(s) for s in skip_roots):
            continue
        if any(_norm(d) in rp.parents and _norm(d) != _norm(ROOT)
               for d in PROTECTED_DIRS if "models" in d.name):
            continue
        if p.is_dir() and p.name in PYCACHE_DIR_NAMES:
            dirs.append(p)
        elif p.is_file() and p.suffix.lower() in PYCACHE_SUFFIXES:
            if cutoff is not None and p.stat().st_mtime >= cutoff:
                continue
            files.append(p)
    total = sum(f.stat().st_size for f in files)
    for d in dirs:
        total += sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
    return dirs, files, total


def main() -> int:
    ap = argparse.ArgumentParser(description="清理项目缓存（默认只预览）")
    ap.add_argument("--dry-run", action="store_true",
                    help="显式预览（默认就是预览；与 --yes 同用时以预览为准）")
    ap.add_argument("--yes", action="store_true", help="真的删除（不加这个只预览）")
    ap.add_argument("--keep-days", type=float, default=0,
                    help="只清理这么多天以前的文件（0 = 全清）")
    ap.add_argument("--only", nargs="+", default=None,
                    choices=["cv", "asr", "tts", "logs", "pycache"],
                    help="只清理指定类别")
    args = ap.parse_args()

    cats = args.only or (list(CACHE_ROOTS.keys()) + ["pycache"])
    print("=" * 66)
    do_delete = bool(args.yes) and not bool(args.dry_run)
    print(" 缓存清理" + ("（预览模式，不会删任何东西）" if not do_delete else "（执行删除）"))
    print("=" * 66)

    plan: list[tuple[str, list[Path], list[Path], int]] = []
    for c in cats:
        if c == "pycache":
            dirs, files, size = scan_pycache(args.keep_days)
            plan.append(("pycache", dirs, files, size))
        else:
            files, size = scan_category(c, args.keep_days)
            dirs = [p for p in CACHE_ROOTS.get(c, []) if p.exists()]
            plan.append((c, dirs, files, size))

    total_files = sum(len(f) for _, _, f, _ in plan)
    total_size = sum(s for *_, s in plan)
    if total_files == 0:
        print("\n没有需要清理的内容。")
        return 0

    for name, dirs, files, size in plan:
        if not files:
            continue
        print(f"\n[{name}] {len(files)} 个文件 / {human(size)}")
        for d in dirs[:3]:
            print(f"    根目录: {d.relative_to(ROOT)}")
        for f in files[:3]:
            print(f"    - {f.relative_to(ROOT)}")
        if len(files) > 3:
            print(f"    ... 还有 {len(files) - 3} 个")

    print("\n" + "-" * 66)
    print(f"合计: {total_files} 个文件 / {human(total_size)}")
    print(f"保护: config/、data/*/persistent/、*_backups/、models/、.dsh-*、dist/")

    for d in LEGACY_DIRS:
        if d.exists() and any(d.rglob("*")):
            print(f"[提醒] 旧目录还有内容（本次不动）: {d.relative_to(ROOT)}")

    if not do_delete:
        print("\n预览结束。真要清理请加 --yes")
        return 0

    removed_f, removed_b = 0, 0
    for name, dirs, files, size in plan:
        for f in files:
            try:
                sz = f.stat().st_size
                f.unlink()
                removed_f += 1
                removed_b += sz
            except OSError as e:
                print(f"  跳过 {f}: {e}")
        if name == "pycache":
            for d in dirs:
                shutil.rmtree(d, ignore_errors=True)
    print(f"\n已删除 {removed_f} 个文件 / {human(removed_b)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
