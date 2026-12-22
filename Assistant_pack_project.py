#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
pack_project.py —— 项目一键打包（上传 GitHub & 备份）

三种模式：
    （默认）              GitHub 模式：源码 + 文档 + 配置
                         排除：隐私数据 / 模型 / 缓存 / 大文件 / .old / .log
    --include-privacy     隐私备份：+ 人脸库 / 声纹库 / 数据库
    --include-models      完整备份：+ 模型文件（很大，慎用）

用法：
    cd /d "E:\\...\\Assistant"

    # 预览（不打包）
    python pack_project.py --dry-run

    # GitHub 模式打包（默认）
    python pack_project.py

    # 隐私备份
    python pack_project.py --include-privacy

    # 完整备份到指定目录
    python pack_project.py --include-models --output "D:\\backup"

    # 打包到当前目录
    python pack_project.py --output .

    # 结构保留式备份（代码 + docs + config/ + 持久数据；不含缓存/日志）
    python pack_project.py --backup
    python pack_project.py --backup --dry-run --no-data     # 只要代码和配置

    # 从备份还原（保留目录结构；--dry-run 预览、--force 允许覆盖）
    python pack_project.py --restore "dist\\Assistant_backup_20261022_003808.zip"
    python pack_project.py --restore <zip> --target D:\\restore_test

输出：
    dist/Assistant_code_github_YYYYMMDD_HHMMSS.zip
    dist/Assistant_code_privacy_YYYYMMDD_HHMMSS.zip
    dist/Assistant_code_full_YYYYMMDD_HHMMSS.zip

注意：
    - zip 内含 .gitignore（项目根无 .gitignore 时自动生成）
    - zip 内含 MANIFEST.txt（打包内容清单）
    - 不打包空目录
"""
from __future__ import annotations

import argparse
import fnmatch
import os
import sys
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path


# ============================================================
# 路径
# ============================================================

ROOT = Path(__file__).resolve().parent
DEFAULT_OUTPUT_DIR = ROOT / "dist"


# ============================================================
# 排除规则
# ============================================================

# 目录名（递归匹配，整个目录跳过）
ALWAYS_EXCLUDE_DIR_NAMES = {
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".git",
    ".venv",
    "venv",
    "snn_env",
    "node_modules",
    ".idea",
    ".vscode",
    "dist",
    ".tox",
    ".nox",
    "model_backups",     # 项目自身的备份目录
    "sample_backups",    # 项目自身的备份目录
    ".dsh-dev",          # AI 助手的过程记录（计划/QA/备份/日志，不该进代码包）
    ".dsh-meow",         # 记忆库（sqlite + wal，含个人数据）
    "logs",              # 运行日志 + 历史文档副本
}

# 文件名后缀（永远排除）
ALWAYS_EXCLUDE_SUFFIXES = (
    ".pyc", ".pyo", ".pyd",
    ".tmp", ".lnk",
    ".old",
    ".log",              # 日志一律不打包
    ".wav",              # 生成/录制的音频（TTS 产物、测试音）不打包
)

# 文件名（精确匹配，永远排除，大小写不敏感）
_ALWAYS_EXCLUDE_NAMES_RAW = {
    ".DS_Store",
    "Thumbs.db",
    "desktop.ini",
}
_ALWAYS_EXCLUDE_NAMES_LOWER = {n.lower() for n in _ALWAYS_EXCLUDE_NAMES_RAW}

# 文件名通配（永远排除）
ALWAYS_EXCLUDE_PATTERNS = (
    "*.zip",
    "*.tar.bz2",
    "*.tar.gz",
    "*.tgz",
    "*.7z",
    "*.rar",
    "*.gguf",
)

# 隐私数据（默认排除，--include-privacy 保留）
PRIVACY_PREFIXES = (
    # 2026-10-22 新目录结构：持久数据在 data/*_data/persistent/
    "data/cv_data/persistent/",
    "data/asr_data/persistent/",
    # 旧结构兜底（万一历史目录还在）
    "CV/data/",
    "ASR/data/",
)

# 缓存与日志：任何模式（发布/备份）都不进包
ALWAYS_EXCLUDE_PREFIXES = (
    "data/cv_data/cache/",
    "data/asr_data/cache/",
    "data/tts_data/cache/",
    "data/logs/",
    "logs/",
)

# 模型（默认排除，--include-models 保留）
MODEL_PREFIXES = (
    "CV/models/",
    "ASR/models/",
)


# ---- .gitignore 模板（项目里没有时自动生成）----
GITIGNORE_TEMPLATE = """\
# Python
__pycache__/
*.py[cod]
*$py.class
*.so
.Python
venv/
.venv/
snn_env/
ENV/

# 数据（隐私）——2026-10-22 新目录结构
data/cv_data/persistent/*
data/asr_data/persistent/*
data/cv_data/cache/
data/asr_data/cache/
data/tts_data/cache/
data/logs/
data/sample_backups/
data/model_backups/

# 旧结构（兜底）
CV/data/
ASR/data/

# 模型
CV/models/
ASR/models/

# 大文件
*.zip
*.tar.bz2
*.tar.gz
*.gguf
*.onnx
*.pt
*.pth

# 日志
logs/*.log
*.log

# IDE
.idea/
.vscode/

# 系统
*.lnk
*.old
*.tmp
.DS_Store
Thumbs.db
desktop.ini

# 输出
dist/
"""


# ============================================================
# 打包模式
# ============================================================

@dataclass
class PackMode:
    name: str
    include_privacy: bool = False
    include_models: bool = False

    @property
    def display_name(self) -> str:
        return {
            "github": "GitHub 模式",
            "privacy": "隐私备份模式",
            "full": "完整备份模式",
        }.get(self.name, self.name)


# ============================================================
# 工具
# ============================================================

def _ts() -> str:
    t = time.time()
    lt = time.localtime(t)
    return f"[{lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d}]"


def _rel_posix(path: Path) -> str:
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def human_size(n: int) -> str:
    for unit in ["B", "KB", "MB", "GB"]:
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


# ============================================================
# 排除判断
# ============================================================

def should_exclude(rel: str, name: str, mode: PackMode) -> bool:
    """判断文件是否应排除"""
    lower = name.lower()

    # .gitkeep 永远保留（占位符）
    if name == ".gitkeep":
        return False

    # 缓存与日志：任何模式都排除
    for pref in ALWAYS_EXCLUDE_PREFIXES:
        if rel.startswith(pref):
            return True

    # 永远排除的后缀
    for suf in ALWAYS_EXCLUDE_SUFFIXES:
        if lower.endswith(suf):
            return True

    # 永远排除的精确名（大小写不敏感）
    if lower in _ALWAYS_EXCLUDE_NAMES_LOWER:
        return True

    # 永远排除的通配
    for pat in ALWAYS_EXCLUDE_PATTERNS:
        if fnmatch.fnmatch(lower, pat):
            return True

    # 隐私数据（除非 include_privacy）
    if not mode.include_privacy:
        for prefix in PRIVACY_PREFIXES:
            if rel == prefix or rel.startswith(prefix):
                return True

    # 模型（除非 include_models）
    if not mode.include_models:
        for prefix in MODEL_PREFIXES:
            if rel == prefix or rel.startswith(prefix):
                return True

    return False


# ============================================================
# 扫描
# ============================================================

@dataclass
class ScanResult:
    files: list[tuple[Path, str]] = field(default_factory=list)
    excluded_count: int = 0
    excluded_size: int = 0
    total_files: int = 0
    total_size: int = 0
    include_size: int = 0

    @property
    def include_count(self) -> int:
        return len(self.files)


def scan(mode: PackMode) -> ScanResult:
    """遍历项目，返回应打包的文件列表"""
    result = ScanResult()

    for dirpath, dirnames, filenames in os.walk(ROOT, topdown=True):
        # 剪枝：不进入永远排除的目录
        dirnames[:] = [
            d for d in dirnames
            if d not in ALWAYS_EXCLUDE_DIR_NAMES
        ]

        current = Path(dirpath)
        for fn in filenames:
            path = current / fn
            try:
                size = path.stat().st_size
            except OSError:
                continue

            result.total_files += 1
            result.total_size += size

            rel = _rel_posix(path)
            if should_exclude(rel, fn, mode):
                result.excluded_count += 1
                result.excluded_size += size
                continue

            result.files.append((path, rel))
            result.include_size += size

    return result


# ============================================================
# 按顶层目录分组
# ============================================================

def group_by_top(files: list[tuple[Path, str]]) -> dict[str, list[tuple[Path, str]]]:
    groups: dict[str, list[tuple[Path, str]]] = {}
    for path, rel in files:
        top = rel.split("/")[0] if "/" in rel else "(root)"
        groups.setdefault(top, []).append((path, rel))
    return groups


# ============================================================
# 打印
# ============================================================

LARGE_FILE_WARN = 1 * 1024 * 1024  # 1 MB


def print_scan_report(result: ScanResult, mode: PackMode):
    print()
    print(f" 模式: {mode.display_name}")
    print(f" 项目: {ROOT}")
    print()
    print(f" 扫描统计:")
    print(f"   总文件:   {result.total_files}  ({human_size(result.total_size)})")
    print(f"   排除:     {result.excluded_count}  ({human_size(result.excluded_size)})")
    print(f"   包含:     {result.include_count}  ({human_size(result.include_size)})")
    print()

    groups = group_by_top(result.files)
    if not groups:
        print(" [警告] 没有可打包的文件")
        return

    print(f" 包含文件分布（按顶层目录）:")
    print(f"   {'目录':<25s} {'文件数':>6s} {'大小':>10s}")
    print("   " + "-" * 45)

    for top in sorted(groups, key=lambda x: (x != "(root)", x)):
        entries = groups[top]
        size = sum(p.stat().st_size for p, _ in entries if p.exists())
        disp = top if top != "(root)" else "(根目录)"
        print(f"   {disp:<25s} {len(entries):>6d} {human_size(size):>10s}")

    print()

    # 提示 > 1MB 的文件
    large = []
    for p, r in result.files:
        try:
            sz = p.stat().st_size
        except OSError:
            continue
        if sz > LARGE_FILE_WARN:
            large.append((sz, r))

    if large:
        large.sort(reverse=True)
        print(f" [提示] 包含 {len(large)} 个大于 1MB 的文件（前 10）：")
        for sz, r in large[:10]:
            print(f"   {human_size(sz):>10s}  {r}")
        print()


# ============================================================
# MANIFEST
# ============================================================

def build_manifest(result: ScanResult, mode: PackMode) -> str:
    lines = []
    lines.append("=" * 78)
    lines.append(" Assistant 项目打包清单")
    lines.append("=" * 78)
    lines.append(f" 生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append(f" 打包模式: {mode.display_name}")
    lines.append(f" 项目路径: {ROOT}")
    lines.append(f" 文件数:   {result.include_count}")
    lines.append(f" 总大小:   {human_size(result.include_size)}")
    lines.append("=" * 78)
    lines.append("")

    groups = group_by_top(result.files)
    for top in sorted(groups, key=lambda x: (x != "(root)", x)):
        entries = groups[top]
        disp = top if top != "(root)" else "(根目录)"
        lines.append(f"--- {disp} ({len(entries)} 个文件) ---")
        for path, rel in sorted(entries, key=lambda x: x[1]):
            try:
                sz = path.stat().st_size
            except OSError:
                sz = 0
            lines.append(f"  {human_size(sz):>10s}  {rel}")
        lines.append("")

    return "\n".join(lines)


# ============================================================
# 打包
# ============================================================

def pack(mode: PackMode, output_dir: Path) -> Path | None:
    print(f"{_ts()} 扫描文件...")
    result = scan(mode)

    if result.include_count == 0:
        print(f"{_ts()} [错误] 没有可打包的文件")
        return None

    print_scan_report(result, mode)

    # ---- 输出路径 ----
    output_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    zip_name = f"Assistant_code_{mode.name}_{ts}.zip"
    zip_path = output_dir / zip_name

    # ---- 准备 .gitignore ----
    gitignore_path = ROOT / ".gitignore"
    if gitignore_path.exists():
        print(f"{_ts()} 使用项目现有 .gitignore")
        gitignore_content = gitignore_path.read_text(encoding="utf-8")
    else:
        print(f"{_ts()} 自动生成 .gitignore（项目根无 .gitignore）")
        gitignore_content = GITIGNORE_TEMPLATE

    # ---- 准备 MANIFEST ----
    manifest_content = build_manifest(result, mode)

    # ---- 写入 zip ----
    print(f"{_ts()} 打包到 {zip_path.name} ...")
    t0 = time.time()

    try:
        with zipfile.ZipFile(zip_path, "w",
                             compression=zipfile.ZIP_DEFLATED,
                             compresslevel=6) as zf:
            for path, rel in result.files:
                try:
                    zf.write(path, rel)
                except Exception as e:
                    print(f"  [警告] 跳过 {rel}: "
                          f"{type(e).__name__}: {e}")

            zf.writestr(".gitignore", gitignore_content)
            zf.writestr("MANIFEST.txt", manifest_content)
    except Exception as e:
        print(f"{_ts()} [错误] 打包失败: {type(e).__name__}: {e}")
        if zip_path.exists():
            try:
                zip_path.unlink()
            except Exception:
                pass
        return None

    elapsed = time.time() - t0
    zip_size = zip_path.stat().st_size
    ratio = (1 - zip_size / max(1, result.include_size)) * 100

    print()
    print("=" * 78)
    print(f" 打包完成！")
    print("=" * 78)
    print(f" 文件: {zip_path}")
    print(f" 大小: {human_size(zip_size)}  "
          f"(源 {human_size(result.include_size)}, "
          f"压缩率 {ratio:.1f}%)")
    print(f" 耗时: {elapsed:.2f}s")
    print(f" 包含: {result.include_count} 个文件")
    print("=" * 78)
    print()

    print(" 提示:")
    print(f"   - 解压到新目录即可上传 GitHub")
    print(f"   - .gitignore 已自动包含（避免误提交隐私数据和模型）")
    print(f"   - MANIFEST.txt 列出了打包内容")
    if mode.name == "github":
        print(f"   - 如需带隐私数据备份，用 --include-privacy")
        print(f"   - 如需带模型完整备份，用 --include-models（文件会很大）")
    print()

    return zip_path


# ============================================================
# 结构保留式备份 / 还原（2026-10-22 新增）
# ============================================================

BACKUP_META_NAME = "BACKUP_INFO.txt"
BACKUP_SKIP_IN_RESTORE = {"MANIFEST.txt", BACKUP_META_NAME, ".gitignore"}


def _sha256_file(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_cache_rel(rel: str) -> bool:
    for pref in ALWAYS_EXCLUDE_PREFIXES:
        if rel.startswith(pref):
            return True
    return False


def _backup_prefix_ok(rel: str) -> bool:
    """备份时排除：缓存/日志/过程记录/输出/模型（由 mode 决定）"""
    for pref in ("dist/", ".dsh-dev/", ".dsh-meow/", "logs/"):
        if rel.startswith(pref):
            return False
    if _is_cache_rel(rel):
        return False
    return True


def do_backup(output_dir: Path, include_data: bool = True,
              include_models: bool = False, dry_run: bool = False) -> Path | None:
    """结构保留式备份：代码 + 文档 + config/ (+ persistent 数据) (+ 模型)。

    与「发布包」的区别：
      * 默认含 config/ 与 data/*_data/persistent/（可整体还原）
      * 不含缓存、日志、.dsh-*、dist/
      * MANIFEST.txt 带 sha256，BACKUP_INFO.txt 写明还原根目录
      * 文件名固定前缀 Assistant_backup_
    """
    mode = PackMode(name="backup",
                    include_privacy=include_data,
                    include_models=include_models)
    result = scan(mode)
    # 再过滤掉缓存与过程目录（scan 只按目录名剪枝，这里按前缀兜底）
    kept = [(p, r) for (p, r) in result.files if _backup_prefix_ok(r)]
    dropped = len(result.files) - len(kept)
    result.files = kept
    result.include_size = sum(p.stat().st_size for p, _ in kept)

    print(f"{_ts()} 备份扫描完成：{len(kept)} 个文件 / {human_size(result.include_size)}"
          + (f"（额外排除缓存 {dropped} 个）" if dropped else ""))

    if not kept:
        print(f"{_ts()} [错误] 没有可备份的文件")
        return None

    if dry_run:
        print_scan_report(result, mode)
        print(f"{_ts()} [DRY-RUN] 未实际备份")
        return None

    output_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    zip_path = output_dir / f"Assistant_backup_{ts}.zip"

    # 清单：路径 + 大小 + sha256（还原时可逐个核对）
    lines = [
        "=" * 78,
        " Assistant 结构保留式备份",
        "=" * 78,
        f" 生成时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f" 项目根:   {ROOT}",
        f" 文件数:   {len(kept)}",
        f" 总大小:   {human_size(result.include_size)}",
        " 说明:     解压到项目根即可还原；MANIFEST 第三列是 sha256",
        "=" * 78,
        "",
        "sha256                                                            size  path",
    ]
    for path, rel in sorted(kept, key=lambda x: x[1]):
        try:
            sz = path.stat().st_size
            digest = _sha256_file(path)
        except OSError as e:
            print(f"  [警告] 读取失败，跳过 {rel}: {e}")
            continue
        lines.append(f"{digest}  {sz:>10d}  {rel}")

    info = [
        f"备份根目录: {ROOT}",
        "还原方式:",
        "    python Assistant_pack_project.py --restore <备份.zip>",
        "    （或直接解压到项目根，目录结构与原项目一致）",
        "",
        "包含内容: 代码 / docs / config/ / data/*_data/persistent/（可选模型）",
        "不含内容: 缓存、日志、.dsh-dev、.dsh-meow、dist、模型（除非 --include-models）",
    ]

    print(f"{_ts()} 写入 {zip_path.name} ...")
    t0 = time.time()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path, rel in sorted(kept, key=lambda x: x[1]):
            try:
                zf.write(path, rel)
            except Exception as e:
                print(f"  [警告] 跳过 {rel}: {type(e).__name__}: {e}")
        zf.writestr("MANIFEST.txt", "\n".join(lines) + "\n")
        zf.writestr(BACKUP_META_NAME, "\n".join(info) + "\n")

    zsize = zip_path.stat().st_size
    print()
    print("=" * 78)
    print(" 结构保留式备份完成")
    print("=" * 78)
    print(f" 文件: {zip_path}")
    print(f" 大小: {human_size(zsize)}（源 {human_size(result.include_size)}）")
    print(f" 耗时: {time.time() - t0:.2f}s   包含 {len(kept)} 个文件")
    print(f" 还原: python Assistant_pack_project.py --restore \"{zip_path.name}\"")
    print("=" * 78)
    print()
    return zip_path


def do_restore(zip_path: Path, target: Path, force: bool = False,
               dry_run: bool = False) -> bool:
    """把结构保留式备份还原到 target（默认项目根），保留相对路径。"""
    if not zip_path.exists():
        print(f"[错误] 找不到备份文件: {zip_path}")
        return False

    with zipfile.ZipFile(zip_path) as zf:
        names = [n for n in zf.namelist() if n not in BACKUP_SKIP_IN_RESTORE]
        # 防止路径穿越
        safe = []
        for n in names:
            np = Path(n)
            if np.is_absolute() or ".." in np.parts:
                print(f"[警告] 跳过可疑路径: {n}")
                continue
            safe.append(n)

        conflicts = [n for n in safe if (target / n).exists() and not dry_run]
        if conflicts and not force:
            print(f"[中止] 目标位置已有 {len(conflicts)} 个同名文件（前 10 个）：")
            for c in conflicts[:10]:
                print(f"    {c}")
            print("  加 --force 允许覆盖，或换 --target 目录")
            return False

        print(f"还原 {len(safe)} 个文件 → {target}"
              + ("（预览）" if dry_run else ""))
        for n in safe:
            dst = target / n
            if dry_run:
                print(f"    {n}")
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(n) as src, open(dst, "wb") as out:
                out.write(src.read())
    print("还原完成" if not dry_run else "预览结束（未写入）")
    return True


# ============================================================
# 入口
# ============================================================

def main():
    parser = argparse.ArgumentParser(
        description="Assistant 项目一键打包",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
模式说明:
  （默认）           GitHub 模式：源码 + 文档 + 配置，排除隐私/模型/缓存
  --include-privacy  隐私发布包：+ 数据（人脸库 / 声纹库）
  --include-models   完整包：+ 模型文件（很大，慎用）
  --backup           结构保留式备份：代码 + docs + config/ + 持久数据
                     （不含缓存、日志、.dsh-*；解压到项目根即可还原）
  --restore ZIP      从上述备份还原（--dry-run 预览，--force 允许覆盖）

示例:
  python pack_project.py --dry-run
  python pack_project.py
  python pack_project.py --include-privacy
  python pack_project.py --include-models --output "D:\\\\backup"
  python pack_project.py --output .
""",
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="预览（不实际打包）")
    parser.add_argument("--include-privacy", action="store_true",
                        help="包含隐私数据（人脸库/声纹库/数据库）")
    parser.add_argument("--include-models", action="store_true",
                        help="包含模型文件（会非常大）")
    parser.add_argument("--output", type=str, default=None,
                        help="输出目录（默认 dist/）")
    parser.add_argument("--backup", action="store_true",
                        help="结构保留式备份（代码+配置+持久数据，不含缓存/日志）")
    parser.add_argument("--no-data", action="store_true",
                        help="配合 --backup：不包含 data/*_data/persistent/")
    parser.add_argument("--restore", type=str, default=None, metavar="ZIP",
                        help="从结构保留式备份还原（保留目录结构）")
    parser.add_argument("--target", type=str, default=None,
                        help="配合 --restore：还原到指定目录（默认项目根）")
    parser.add_argument("--force", action="store_true",
                        help="配合 --restore：允许覆盖已存在文件")
    args = parser.parse_args()

    print()
    print("=" * 78)
    print(" Assistant 项目一键打包")
    print("=" * 78)
    print(f" 项目根: {ROOT}")

    # 确定模式
    if args.include_models:
        mode = PackMode(name="full",
                        include_privacy=True,
                        include_models=True)
    elif args.include_privacy:
        mode = PackMode(name="privacy",
                        include_privacy=True,
                        include_models=False)
    else:
        mode = PackMode(name="github",
                        include_privacy=False,
                        include_models=False)

    # 确定输出目录
    if args.output:
        output_dir = Path(args.output)
        if not output_dir.is_absolute():
            output_dir = ROOT / output_dir
    else:
        output_dir = DEFAULT_OUTPUT_DIR

    # ---- 还原 ----
    if args.restore:
        zp = Path(args.restore)
        if not zp.is_absolute():
            zp = (output_dir / zp) if not zp.exists() else zp
        target = Path(args.target) if args.target else ROOT
        if not target.is_absolute():
            target = ROOT / target
        print(f" 还原来源: {zp}")
        print(f" 还原目标: {target}")
        ok = do_restore(zp, target, force=args.force, dry_run=args.dry_run)
        sys.exit(0 if ok else 1)

    # ---- 结构保留式备份 ----
    if args.backup:
        do_backup(output_dir,
                  include_data=not args.no_data,
                  include_models=args.include_models,
                  dry_run=args.dry_run)
        return

    # ---- dry-run ----
    if args.dry_run:
        print()
        print(f"{_ts()} [DRY-RUN] 扫描中...")
        result = scan(mode)
        print_scan_report(result, mode)
        print(f"{_ts()} [DRY-RUN] 未实际打包，去掉 --dry-run 即可执行")
        print()
        return

    # ---- 实际打包 ----
    try:
        pack(mode, output_dir)
    except Exception as e:
        print(f"\n[FATAL] {type(e).__name__}: {e}", file=sys.stderr)
        raise


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[中断]")
        sys.exit(130)