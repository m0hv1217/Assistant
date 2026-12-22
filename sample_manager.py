#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
sample_manager.py —— 样本数据管理工具

管理 CV（人脸识别）和 ASR（声纹识别）的样本数据：
    - backup:  备份当前样本到 data/sample_backups/*.zip
    - delete:  清除样本（上传 GitHub 前去除隐私）
    - restore: 从备份恢复
    - list:    列出所有备份
    - show:    显示当前样本概况

用法：
    # 交互模式
    python sample_manager.py

    # 直接调用
    python sample_manager.py show
    python sample_manager.py backup
    python sample_manager.py backup --tag before_clean
    python sample_manager.py list
    python sample_manager.py delete --yes
    python sample_manager.py delete --with-backup --yes
    python sample_manager.py restore <backup_name>
    python sample_manager.py info <backup_name>
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
import zipfile
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional


# ============================================================
# 路径配置
# ============================================================

ROOT = Path(__file__).resolve().parent
BACKUP_DIR = ROOT / "data" / "sample_backups"

BACKUP_VERSION = "1.0"


# ============================================================
# 样本目标清单
# ============================================================

@dataclass
class Target:
    module: str          # CV / ASR
    desc: str            # 中文描述
    path: Path           # 绝对路径
    is_dir: bool
    required: bool = True    # 缺失时是否警告


def build_targets() -> list[Target]:
    return [
        # ---------- CV 人脸 ----------
        Target("CV", "人脸数据库 (SQLite)",
               ROOT / "data" / "cv_data" / "persistent" / "faces.db",
               is_dir=False, required=True),
        Target("CV", "人脸向量 (.npy)",
               ROOT / "data" / "cv_data" / "persistent" / "embeddings",
               is_dir=True, required=True),
        Target("CV", "人脸快照",
               ROOT / "data" / "cv_data" / "cache" / "snapshots",
               is_dir=True, required=False),
        Target("CV", "临时文件",
               ROOT / "data" / "cv_data" / "cache" / "tmp",
               is_dir=True, required=False),

        # ---------- ASR 声纹 ----------
        Target("ASR", "声纹数据库 (SQLite)",
               ROOT / "data" / "asr_data" / "persistent" / "speaker" / "speakers.db",
               is_dir=False, required=False),
        Target("ASR", "声纹向量 (.npy)",
               ROOT / "data" / "asr_data" / "persistent" / "speaker" / "embeddings",
               is_dir=True, required=False),
    ]


# ============================================================
# 工具函数
# ============================================================

def _ts() -> str:
    t = time.time()
    lt = time.localtime(t)
    ms = int((t - int(t)) * 1000)
    return f"[{lt.tm_hour:02d}:{lt.tm_min:02d}:{lt.tm_sec:02d}.{ms:03d}]"


def _now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _ts_filename() -> str:
    return time.strftime("%Y%m%d_%H%M%S")


def human_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    for unit in ["KB", "MB", "GB"]:
        n /= 1024
        if n < 1024:
            return f"{n:.1f} {unit}"
    return f"{n:.1f} TB"


def dir_stats(path: Path) -> tuple[int, int]:
    """返回 (总字节, 文件数)"""
    if not path.exists():
        return 0, 0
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


def target_stats(t: Target) -> tuple[int, int]:
    return dir_stats(t.path)


# ============================================================
# 备份核心
# ============================================================

def _iter_files_in_target(t: Target):
    """yield (绝对路径, zip 内相对路径)"""
    if not t.path.exists():
        return
    rel_root = t.path.relative_to(ROOT).as_posix()
    if t.path.is_file():
        yield t.path, rel_root
    else:
        for f in t.path.rglob("*"):
            if f.is_file():
                yield f, f.relative_to(ROOT).as_posix()


def create_backup(tag: str = "", targets: Optional[list[Target]] = None
                  ) -> Optional[Path]:
    """创建备份，返回 zip 路径或 None"""
    targets = targets or build_targets()

    # 收集实际存在的目标
    existing = [t for t in targets if t.path.exists()]
    if not existing:
        print(f"  [错误] 没有任何样本可备份")
        return None

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)

    ts = _ts_filename()
    name = f"sample_backup_{ts}"
    if tag:
        # 标签做简单清洗
        clean_tag = "".join(c if c.isalnum() or c in "-_" else "_"
                            for c in tag)
        name += f"_{clean_tag}"
    zip_path = BACKUP_DIR / f"{name}.zip"

    # 统计
    total_files = 0
    total_bytes = 0
    contents = []

    print(f"  打包中...")

    try:
        with zipfile.ZipFile(zip_path, "w",
                             compression=zipfile.ZIP_DEFLATED,
                             compresslevel=6) as zf:
            # 1. 样本文件
            for t in existing:
                t_files = 0
                t_bytes = 0
                for abs_p, arcname in _iter_files_in_target(t):
                    try:
                        zf.write(abs_p, arcname)
                        t_files += 1
                        t_bytes += abs_p.stat().st_size
                    except Exception as e:
                        print(f"  [警告] 跳过 {abs_p}: {e}")
                total_files += t_files
                total_bytes += t_bytes
                contents.append({
                    "module": t.module,
                    "desc": t.desc,
                    "rel_path": t.path.relative_to(ROOT).as_posix(),
                    "file_count": t_files,
                    "size_bytes": t_bytes,
                })

            # 2. 元数据
            meta = {
                "version": BACKUP_VERSION,
                "name": name,
                "timestamp": _now_str(),
                "tag": tag,
                "root": str(ROOT),
                "total_files": total_files,
                "total_bytes": total_bytes,
                "contents": contents,
            }
            zf.writestr("metadata.json",
                        json.dumps(meta, ensure_ascii=False, indent=2))
    except Exception as e:
        print(f"  [错误] 打包失败: {type(e).__name__}: {e}")
        if zip_path.exists():
            zip_path.unlink()
        return None

    actual_size = zip_path.stat().st_size
    ratio = (1 - actual_size / total_bytes) * 100 if total_bytes else 0
    print(f"  [OK] 备份已创建:")
    print(f"       {zip_path}")
    print(f"       原始: {human_size(total_bytes)}  "
          f"压缩后: {human_size(actual_size)}  "
          f"(压缩率 {ratio:.1f}%)")
    print(f"       共 {total_files} 个文件，{len(contents)} 个目标")
    return zip_path


# ============================================================
# 删除核心
# ============================================================

def delete_samples(targets: Optional[list[Target]] = None,
                   skip_confirm: bool = False) -> bool:
    """删除样本数据（保留空目录结构）"""
    targets = targets or build_targets()

    # 统计
    plan = []
    total_files = 0
    total_bytes = 0
    for t in targets:
        if not t.path.exists():
            continue
        size, count = target_stats(t)
        if count == 0:
            continue
        plan.append((t, size, count))
        total_files += count
        total_bytes += size

    if not plan:
        print(f"  [提示] 没有可删除的样本")
        return True

    # 打印计划
    print()
    print("  将要删除以下样本:")
    print(f"  {'模块':<6s} {'描述':<25s} {'文件数':>8s} {'大小':>10s}")
    print("  " + "-" * 56)
    for t, size, count in plan:
        print(f"  {t.module:<6s} {t.desc:<25s} {count:>8d} {human_size(size):>10s}")
    print("  " + "-" * 56)
    print(f"  {'合计':<6s} {'':<25s} {total_files:>8d} {human_size(total_bytes):>10s}")
    print()

    # 确认
    if not skip_confirm:
        try:
            ans = input("  确认删除？输入 yes 继续: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\n  [取消]")
            return False
        if ans != "yes":
            print("  [取消]")
            return False

    # 删除
    print()
    print("  删除中...")
    ok_count = 0
    fail_count = 0

    for t, _, _ in plan:
        try:
            if t.path.is_file():
                t.path.unlink()
                ok_count += 1
            else:
                # 目录：清空内容但保留目录
                for item in t.path.iterdir():
                    if item.is_dir():
                        shutil.rmtree(item)
                    else:
                        item.unlink()
                ok_count += 1
        except Exception as e:
            print(f"  [警告] 删除 {t.path} 失败: {type(e).__name__}: {e}")
            fail_count += 1

    print(f"  [OK] 已删除 {ok_count} 个目标，失败 {fail_count} 个")
    print(f"       共清理 {total_files} 个文件，{human_size(total_bytes)}")
    return fail_count == 0


# ============================================================
# 恢复核心
# ============================================================

def list_backups() -> list[dict]:
    """列出所有备份，按时间倒序"""
    if not BACKUP_DIR.exists():
        return []

    backups = []
    for zf in sorted(BACKUP_DIR.glob("*.zip"), reverse=True):
        info = {
            "path": zf,
            "name": zf.stem,
            "size_bytes": zf.stat().st_size,
            "mtime": zf.stat().st_mtime,
        }
        # 尝试读取 metadata
        try:
            with zipfile.ZipFile(zf, "r") as z:
                if "metadata.json" in z.namelist():
                    meta = json.loads(z.read("metadata.json").decode("utf-8"))
                    info["tag"] = meta.get("tag", "")
                    info["timestamp"] = meta.get("timestamp", "")
                    info["total_files"] = meta.get("total_files", 0)
                    info["total_bytes"] = meta.get("total_bytes", 0)
                    info["contents"] = meta.get("contents", [])
        except Exception:
            pass
        backups.append(info)

    return backups


def _print_backup_table(backups: list[dict]):
    if not backups:
        print("  (无备份)")
        return

    print()
    print(f"  {'#':<4s} {'名称':<42s} {'原始':>10s} {'压缩':>10s} {'标签':<15s}")
    print("  " + "-" * 86)
    for i, b in enumerate(backups):
        name = b["name"]
        if len(name) > 42:
            name = name[:40] + ".."
        orig = human_size(b.get("total_bytes", 0))
        comp = human_size(b["size_bytes"])
        tag = b.get("tag", "")[:15]
        print(f"  {i:<4d} {name:<42s} {orig:>10s} {comp:>10s} {tag:<15s}")
    print()


def restore_backup(backup_name: str,
                   targets: Optional[list[Target]] = None,
                   skip_confirm: bool = False) -> bool:
    """从备份恢复"""
    targets = targets or build_targets()

    # 定位备份文件
    zip_path = BACKUP_DIR / backup_name
    if not zip_path.exists():
        # 尝试加 .zip
        zip_path = BACKUP_DIR / f"{backup_name}.zip"
    if not zip_path.exists():
        # 尝试前缀匹配
        candidates = list(BACKUP_DIR.glob(f"{backup_name}*.zip"))
        if len(candidates) == 1:
            zip_path = candidates[0]
        elif len(candidates) > 1:
            print(f"  [错误] '{backup_name}' 匹配到多个备份，请指定完整名称:")
            for c in candidates:
                print(f"         {c.stem}")
            return False
        else:
            print(f"  [错误] 备份不存在: {backup_name}")
            return False

    # 读 metadata
    meta = {}
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            if "metadata.json" in zf.namelist():
                meta = json.loads(zf.read("metadata.json").decode("utf-8"))
            # 安全检查
            for name in zf.namelist():
                if name.startswith("/") or ".." in name:
                    print(f"  [错误] 备份包含危险路径: {name}")
                    return False
    except Exception as e:
        print(f"  [错误] 读取备份失败: {type(e).__name__}: {e}")
        return False

    # 打印预览
    print()
    print(f"  备份: {zip_path.name}")
    print(f"  时间: {meta.get('timestamp', '?')}")
    print(f"  标签: {meta.get('tag', '(无)')}")
    print(f"  内容:")
    for c in meta.get("contents", []):
        print(f"    - [{c.get('module', '?')}] {c.get('desc', '?')}  "
              f"({c.get('file_count', 0)} 个文件，"
              f"{human_size(c.get('size_bytes', 0))})")
    print()

    # 确认
    if not skip_confirm:
        print("  [警告] 恢复会先清除当前样本！")
        try:
            ans = input("  确认恢复？输入 yes 继续: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\n  [取消]")
            return False
        if ans != "yes":
            print("  [取消]")
            return False

    # 先清除当前样本
    print()
    print("  清除现有样本...")
    delete_samples(targets, skip_confirm=True)

    # 解压
    print()
    print("  解压中...")
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for name in zf.namelist():
                if name == "metadata.json":
                    continue
                # 跳过目录条目（会随文件创建）
                if name.endswith("/"):
                    continue
                target_path = ROOT / name
                target_path.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(name) as src, open(target_path, "wb") as dst:
                    shutil.copyfileobj(src, dst)
    except Exception as e:
        print(f"  [错误] 解压失败: {type(e).__name__}: {e}")
        return False

    # 统计
    total_files = 0
    total_bytes = 0
    for t in targets:
        if not t.path.exists():
            continue
        size, count = target_stats(t)
        total_files += count
        total_bytes += size

    print(f"  [OK] 恢复完成")
    print(f"       共 {total_files} 个文件，{human_size(total_bytes)}")
    return True


# ============================================================
# 命令实现
# ============================================================

def cmd_show(targets: Optional[list[Target]] = None):
    """显示当前样本概况"""
    targets = targets or build_targets()

    print()
    print(f"  {'模块':<6s} {'描述':<25s} {'状态':<8s} {'文件数':>8s} {'大小':>10s}")
    print("  " + "-" * 66)

    total_files = 0
    total_bytes = 0
    missing_required = []

    for t in targets:
        exists = t.path.exists()
        size, count = target_stats(t) if exists else (0, 0)

        if exists and count > 0:
            status = "OK"
        elif exists and count == 0:
            status = "空"
        elif t.required:
            status = "缺失!"
            missing_required.append(t)
        else:
            status = "缺失"
            continue

        total_files += count
        total_bytes += size

        print(f"  {t.module:<6s} {t.desc:<25s} {status:<8s} "
              f"{count:>8d} {human_size(size):>10s}")

    print("  " + "-" * 66)
    print(f"  {'合计':<6s} {'':<25s} {'':<8s} "
          f"{total_files:>8d} {human_size(total_bytes):>10s}")
    print()

    if missing_required:
        print(f"  [警告] 以下必需样本缺失:")
        for t in missing_required:
            print(f"         - [{t.module}] {t.desc}  ({t.path})")
        print()


def cmd_list():
    backups = list_backups()
    print()
    print(f"  备份目录: {BACKUP_DIR}")
    print(f"  共 {len(backups)} 个备份")
    _print_backup_table(backups)
    print()


def cmd_info(name: str):
    backups = list_backups()
    matched = [b for b in backups if name in b["name"]]
    if not matched:
        print(f"  [错误] 找不到备份: {name}")
        return
    b = matched[0]

    print()
    print("=" * 78)
    print(f" 备份详情: {b['name']}")
    print("=" * 78)
    print(f"  路径: {b['path']}")
    print(f"  时间: {b.get('timestamp', '?')}")
    print(f"  标签: {b.get('tag', '(无)')}")
    print(f"  压缩大小: {human_size(b['size_bytes'])}")
    print(f"  原始大小: {human_size(b.get('total_bytes', 0))}")
    print(f"  文件数: {b.get('total_files', 0)}")
    print()
    print(f"  内容:")
    for c in b.get("contents", []):
        print(f"    [{c.get('module', '?'):<4s}] {c.get('desc', '?'):<25s} "
              f"{c.get('file_count', 0):>6d} 个文件  "
              f"{human_size(c.get('size_bytes', 0)):>10s}")
        print(f"           {c.get('rel_path', '')}")
    print("=" * 78)
    print()


def cmd_backup(tag: str = "") -> bool:
    print(f"{_ts()} [Backup] 创建备份...")
    result = create_backup(tag=tag)
    return result is not None


def cmd_delete(skip_confirm: bool = False, with_backup: bool = False) -> bool:
    if with_backup:
        print(f"{_ts()} [Delete] 先创建备份...")
        if not cmd_backup(tag="before_delete"):
            print(f"{_ts()} [Delete] 备份失败，中止")
            return False
        print()

    print(f"{_ts()} [Delete] 清除样本...")
    return delete_samples(skip_confirm=skip_confirm)


def cmd_restore(name: str, skip_confirm: bool = False) -> bool:
    print(f"{_ts()} [Restore] 恢复备份...")
    return restore_backup(name, skip_confirm=skip_confirm)


# ============================================================
# 交互 shell
# ============================================================

HELP_TEXT = """
可用命令：
  show                  显示当前样本概况
  backup [tag]          创建备份（可选标签）
  list                  列出所有备份
  info <name>           查看备份详情
  delete                删除当前样本（交互确认）
  delete --with-backup  先备份再删除
  restore <name>        从备份恢复
  help                  显示帮助
  exit / quit           退出

示例：
  show
  backup
  backup before_github
  list
  info sample_backup_20261015_203045
  delete --with-backup
  restore sample_backup_20261015_203045
"""


def interactive_shell():
    print()
    print("=" * 78)
    print(" 家庭助手 · 样本数据管理器")
    print("=" * 78)
    print(f" 项目: {ROOT}")
    print(f" 备份目录: {BACKUP_DIR}")
    print("=" * 78)
    print(" 输入 help 查看命令，exit 退出")
    print()

    while True:
        try:
            line = input("sm> ").strip()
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

            elif cmd == "show":
                cmd_show()

            elif cmd == "backup":
                tag = args[0] if args else ""
                cmd_backup(tag=tag)

            elif cmd == "list" or cmd == "ls":
                cmd_list()

            elif cmd == "info":
                if not args:
                    print("  用法: info <backup_name>")
                else:
                    cmd_info(" ".join(args))

            elif cmd == "delete":
                with_backup = "--with-backup" in args
                cmd_delete(with_backup=with_backup)

            elif cmd == "restore":
                if not args:
                    print("  用法: restore <backup_name>")
                    print("  提示: 用 list 查看可用备份")
                else:
                    cmd_restore(" ".join(args))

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
        description="家庭助手样本数据管理器",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=HELP_TEXT,
    )

    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("show", help="显示当前样本概况")

    p_bak = sub.add_parser("backup", help="创建备份")
    p_bak.add_argument("--tag", default="", help="备份标签")

    sub.add_parser("list", help="列出所有备份")
    sub.add_parser("ls", help="同 list")

    p_info = sub.add_parser("info", help="查看备份详情")
    p_info.add_argument("name")

    p_del = sub.add_parser("delete", help="删除样本")
    p_del.add_argument("--yes", action="store_true",
                       help="跳过确认")
    p_del.add_argument("--with-backup", action="store_true",
                       help="删除前先自动备份")

    p_res = sub.add_parser("restore", help="从备份恢复")
    p_res.add_argument("name")
    p_res.add_argument("--yes", action="store_true",
                       help="跳过确认")

    args = parser.parse_args()

    if args.cmd is None:
        interactive_shell()
        return

    if args.cmd == "show":
        cmd_show()
    elif args.cmd == "backup":
        cmd_backup(tag=args.tag)
    elif args.cmd in ("list", "ls"):
        cmd_list()
    elif args.cmd == "info":
        cmd_info(args.name)
    elif args.cmd == "delete":
        cmd_delete(skip_confirm=args.yes, with_backup=args.with_backup)
    elif args.cmd == "restore":
        cmd_restore(args.name, skip_confirm=args.yes)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[中断]")
    except Exception as e:
        print(f"\n[FATAL] {type(e).__name__}: {e}")
        raise