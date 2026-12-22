#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
clean_disk.py
清理 C 盘缓存垃圾（保留 BGE-M3 / CLIP 等模型）

清理目标：
    - NVIDIA DXCache（着色器缓存，~9.5 GB）
    - pip 下载缓存（~950 MB）

保留：
    - ~/.cache/huggingface/  （BGE-M3 等 HF 模型）
    - ~/.cache/clip/         （CLIP 模型）
    - 其他所有模型和项目文件

用法：
    cd /d "E:\...\Assistant"

    # 预览（不删除）
    python clean_disk.py --dry-run

    # 实际清理
    python clean_disk.py

    # 跳过确认
    python clean_disk.py -y
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import time
from pathlib import Path


HOME = Path.home()


# ============================================================
# 要清理的目录
# ============================================================
# (路径, 描述, 是否清空目录内容但保留目录本身)
TARGETS = [
    (
        HOME / "AppData" / "Local" / "NVIDIA" / "DXCache",
        "NVIDIA DXCache（着色器缓存，游戏首帧会慢）",
        True,   # 保留目录，只清内容
    ),
    (
        HOME / "AppData" / "LocalLow" / "NVIDIA" / "DXCache",
        "NVIDIA DXCache（LocalLow，备用位置）",
        True,
    ),
    (
        HOME / "AppData" / "Local" / "pip" / "cache",
        "pip 下载缓存（不影响已安装的包）",
        True,
    ),
]


# ============================================================
# 工具
# ============================================================

def human_size(n: int) -> str:
    for unit in ["B", "KB", "MB", "GB"]:
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def dir_size(path: Path) -> int:
    """统计目录大小（字节）"""
    if not path.exists():
        return 0
    total = 0
    try:
        for p in path.rglob("*"):
            if p.is_file():
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
    except Exception:
        pass
    return total


def count_files(path: Path) -> int:
    if not path.exists():
        return 0
    n = 0
    try:
        for p in path.rglob("*"):
            if p.is_file():
                n += 1
    except Exception:
        pass
    return n


def clear_dir_contents(path: Path) -> tuple[int, int, list[str]]:
    """
    清空目录内容，保留目录本身。
    返回 (成功数, 失败数, 失败列表)
    """
    ok, fail = 0, 0
    errors: list[str] = []
    if not path.exists():
        return 0, 0, []

    for item in list(path.iterdir()):
        try:
            if item.is_dir():
                shutil.rmtree(item, ignore_errors=False)
            else:
                item.unlink()
            ok += 1
        except Exception as e:
            fail += 1
            errors.append(f"{item.name}: {type(e).__name__}: {e}")
    return ok, fail, errors


# ============================================================
# 主流程
# ============================================================

def main():
    parser = argparse.ArgumentParser(
        description="清理 C 盘缓存垃圾",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="预览，不删除")
    parser.add_argument("--yes", "-y", action="store_true",
                        help="跳过确认")
    args = parser.parse_args()

    print()
    print("=" * 78)
    print(" C 盘缓存清理")
    print("=" * 78)

    # ---------- 扫描 ----------
    print()
    print(" 扫描目标...")
    print()
    print(f" {'#':<3} {'描述':<45} {'文件数':<10} {'大小'}")
    print("-" * 90)

    total_size = 0
    valid_targets = []

    for i, (path, desc, keep_dir) in enumerate(TARGETS):
        if not path.exists():
            print(f" [{i}]  {desc:<45} -          -")
            continue
        size = dir_size(path)
        n_files = count_files(path)
        total_size += size
        valid_targets.append((path, desc, keep_dir))

        print(f" [{i}]  {desc:<45} {n_files:<10} {human_size(size)}")

    print()
    print(f" 合计可释放: {human_size(total_size)}")
    print()

    # ---------- 保护清单 ----------
    print(" 保留（不动）:")
    print(f"    {HOME / '.cache' / 'huggingface'}   （HF 模型，含 BGE-M3）")
    print(f"    {HOME / '.cache' / 'clip'}          （CLIP 模型）")
    print(f"    {HOME / '.cache' / 'torch'}         （Torch Hub）")
    print(f"    {HOME / '.cache' / 'bpemb'}         （BPEmb）")
    print()

    if not valid_targets:
        print(" [完成] 没有需要清理的目标")
        return

    # ---------- 确认 ----------
    if not args.dry_run and not args.yes:
        try:
            ans = input(" 确认清理？[y/N]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\n [取消]")
            return
        if ans not in ("y", "yes"):
            print(" [取消]")
            return

    # ---------- 执行 ----------
    print()
    print("=" * 78)
    print(f" {'[DRY-RUN] ' if args.dry_run else ''}开始清理")
    print("=" * 78)

    t0 = time.time()
    total_ok, total_fail = 0, 0
    all_errors: list[str] = []

    for path, desc, keep_dir in valid_targets:
        size_before = dir_size(path)
        print(f"\n--- {desc} ---")
        print(f"  路径: {path}")
        print(f"  大小: {human_size(size_before)}")

        if args.dry_run:
            print(f"  [DRY] 会清空此目录内容（保留目录本身）")
            continue

        ok, fail, errors = clear_dir_contents(path)
        total_ok += ok
        total_fail += fail
        all_errors.extend(errors)

        size_after = dir_size(path)
        freed = size_before - size_after

        print(f"  完成: 成功 {ok} 项 / 失败 {fail} 项")
        print(f"  释放: {human_size(freed)}")

    elapsed = time.time() - t0

    # ---------- 汇总 ----------
    print()
    print("=" * 78)
    if args.dry_run:
        print(f" [DRY-RUN] 预计释放: {human_size(total_size)}")
        print(" 去掉 --dry-run 参数即可执行")
    else:
        print(f" 清理完成，耗时 {elapsed:.1f}s")
        print(f" 处理: {total_ok} 项成功 / {total_fail} 项失败")
        if all_errors:
            print()
            print(" 部分失败（多为正在使用中的文件，可忽略）:")
            for err in all_errors[:10]:
                print(f"   - {err}")
            if len(all_errors) > 10:
                print(f"   ... 还有 {len(all_errors) - 10} 条")
    print("=" * 78)
    print()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[中断]")
    except Exception as e:
        print(f"\n[FATAL] {type(e).__name__}: {e}", file=sys.stderr)
        raise