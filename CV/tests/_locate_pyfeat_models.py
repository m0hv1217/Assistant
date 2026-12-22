"""定位 py-feat 实际加载的模型文件"""
import os
import sys
from pathlib import Path


def scan_dir(path, min_mb=5):
    """列出目录下所有 > min_mb 的文件"""
    p = Path(path)
    if not p.exists():
        return []
    out = []
    try:
        for f in p.rglob("*"):
            if f.is_file():
                try:
                    sz = f.stat().st_size
                    if sz > min_mb * 1024 * 1024:
                        out.append((str(f), sz))
                except OSError:
                    pass
    except Exception:
        pass
    return out


def dir_size(path):
    p = Path(path)
    if not p.exists():
        return 0
    total = 0
    try:
        for f in p.rglob("*"):
            if f.is_file():
                try:
                    total += f.stat().st_size
                except OSError:
                    pass
    except Exception:
        pass
    return total


def human(n):
    for u in ["B", "KB", "MB", "GB"]:
        if n < 1024:
            return f"{n:.1f} {u}"
        n /= 1024
    return f"{n:.1f} TB"


# ============================================================
# 1. 检查已知的候选路径
# ============================================================
print("=" * 78)
print(" [1] 候选路径扫描")
print("=" * 78)

candidates = [
    Path.home() / "AppData" / "Local" / "feat",
    Path.home() / "AppData" / "Local" / "pooch",
    Path.home() / ".cache" / "feat",
    Path.home() / ".feat",
    Path(sys.prefix) / "Lib" / "site-packages" / "feat",
    Path(sys.prefix) / "Lib" / "site-packages" / "feat" / "data",
    Path(sys.prefix) / "Lib" / "site-packages" / "feat" / "resources",
]

found_any = False
for p in candidates:
    if p.exists():
        size = dir_size(p)
        print(f"   {p}")
        print(f"      大小: {human(size)}")
        found_any = True
    else:
        print(f"   {p}")

if not found_any:
    print("  [都没找到] 继续下一步")


# ============================================================
# 2. 用 Python 加载 Detector 并拦截文件访问
# ============================================================
print()
print("=" * 78)
print(" [2] 加载 Detector，拦截模型路径")
print("=" * 78)

# 用 monkey-patch 记录 model_path 的解析
original_exists = Path.exists
accessed_paths = []

def patched_exists(self):
    s = str(self)
    if any(kw in s.lower() for kw in [".pkl", ".pt", ".onnx", ".ckpt",
                                       "au_model", "emotion", "landmark",
                                       "facepose", "face_detector",
                                       "detector", "model"]):
        accessed_paths.append(s)
    return original_exists(self)

Path.exists = patched_exists

try:
    from feat import Detector
    detector = Detector(device="cpu")
    print(f"   Detector 创建成功")
except Exception as e:
    print(f"   失败: {e}")

# 恢复
Path.exists = original_exists

# 打印访问过的路径（去重）
unique = sorted(set(accessed_paths))
print(f"\n  检测到 {len(unique)} 个模型相关路径访问:")
for p in unique[:50]:
    print(f"    {p}")
    # 如果文件存在，显示大小
    fp = Path(p)
    if fp.exists() and fp.is_file():
        print(f"      → {human(fp.stat().st_size)}")


# ============================================================
# 3. 直接查 feat 包内部数据目录
# ============================================================
print()
print("=" * 78)
print(" [3] feat 包内部大文件扫描")
print("=" * 78)

import feat
feat_dir = Path(feat.__file__).parent
print(f"  feat 安装路径: {feat_dir}")
print(f"  总大小: {human(dir_size(feat_dir))}")
print()

big_files = scan_dir(feat_dir, min_mb=5)
if big_files:
    print(f"  包内 > 5MB 的文件（{len(big_files)} 个）:")
    for f, sz in sorted(big_files, key=lambda x: x[1], reverse=True):
        rel = Path(f).relative_to(feat_dir)
        print(f"    {rel}  ({human(sz)})")
else:
    print("  包内没有 > 5MB 的文件——模型在别处")


# ============================================================
# 4. 全局搜索
# ============================================================
print()
print("=" * 78)
print(" [4] 用户目录 + 系统盘全局搜索")
print("=" * 78)

search_roots = [
    Path.home() / "AppData",
    Path.home() / ".cache",
    Path.home() / ".feat",
    Path.home() / ".pooch",
]

for root in search_roots:
    if not root.exists():
        continue
    files = scan_dir(root, min_mb=20)
    if files:
        print(f"\n  {root}:")
        for f, sz in sorted(files, key=lambda x: x[1], reverse=True)[:20]:
            print(f"    {f}")
            print(f"      {human(sz)}")


print()
print("=" * 78)
print(" 完成")
print("=" * 78)