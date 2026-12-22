#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
test_pyfeat.py
py-feat 安装验证 + 特征输出测试

目的：
    1. 确认 py-feat 能在当前环境正常加载
    2. 打印 face_multitask_v2 模型输出的所有特征
    3. 检查输出结构（AU / V-A / Gaze / Head pose / Blendshapes / Landmarks）
    4. 为后续 VisualStateVector 的设计提供数据参考

用法：
    cd /d "E:\...\Assistant\CV"

    # 默认测试图
    python tests/test_pyfeat.py

    # 指定图片
    python tests/test_pyfeat.py --image "C:\path\to\photo.jpg"

    # 只输出，不弹窗口
    python tests/test_pyfeat.py --no-show

    # 把结果保存为 JSON，便于后续对照
    python tests/test_pyfeat.py --save-json result.json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

# 让 cv 模块可导入
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cv2
import numpy as np


# ============================================================
# 默认图片
# ============================================================

DEFAULT_IMAGE = r"<USERPROFILE>\Pictures\Download_Images\02_Mature_Lady_58P_2.jpg"


# ============================================================
# 打印工具
# ============================================================

def banner(title: str):
    print()
    print("=" * 78)
    print(f" {title}")
    print("=" * 78)


def print_shape(name: str, arr):
    try:
        shape = getattr(arr, "shape", None)
        dtype = getattr(arr, "dtype", None)
        print(f"  {name:<24s} shape={str(shape):<20s} dtype={dtype}")
    except Exception as e:
        print(f"  {name:<24s} [异常] {e}")


def print_df(name: str, df):
    try:
        print(f"\n[{name}]  shape={df.shape}")
        print(f"  列名: {list(df.columns)}")
        print(df.to_string(max_rows=3))
    except Exception as e:
        print(f"[{name}] 打印失败: {e}")


# ============================================================
# py-feat 加载（兼容多版本 API）
# ============================================================

def load_detector(device: str = "cpu"):
    """尝试多种方式加载 py-feat Detector，兼容新旧 API"""
    print(f"[加载] 尝试加载 py-feat (device={device})...")

    # 先试新 API（Detectorv2 / face_multitask_v2）
    try:
        from feat import Detector
        print("   找到 feat.Detector")
    except ImportError as e:
        print(f"   无法导入 feat: {e}")
        print()
        print("[提示] 请先安装 py-feat：")
        print("       pip install py-feat")
        sys.exit(1)

    # 尝试用 Detector 的默认配置（新版默认就是 face_multitask_v2）
    try:
        detector = Detector(device=device)
        print(f"   Detector 创建成功: {type(detector).__name__}")
        return detector
    except TypeError:
        # 老版本可能不支持 device 参数
        pass
    except Exception as e:
        print(f"  [警告] Detector(device=...) 失败: {e}")

    try:
        detector = Detector()
        print(f"   Detector 创建成功（默认参数）: {type(detector).__name__}")
        return detector
    except Exception as e:
        print(f"   Detector 创建失败: {e}")
        sys.exit(1)


# ============================================================
# 提取特征
# ============================================================

def extract_all(detector, img_path: Path):
    """对单张图片调用 py-feat，返回原始 Fex 对象"""
    print(f"\n[推理] 图片: {img_path}")
    if not img_path.exists():
        print(f"   文件不存在")
        sys.exit(1)

    img = cv2.imread(str(img_path))
    if img is None:
        print(f"   无法读取图片")
        sys.exit(1)

    h, w = img.shape[:2]
    print(f"  尺寸: {w}x{h}")

    t0 = time.time()
    try:
        # py-feat 新版本支持传路径或 numpy 数组
        fex = detector.detect_image(str(img_path))
    except Exception as e:
        print(f"  [detect_image] 失败: {e}")
        print(f"  尝试传 numpy 数组...")
        try:
            fex = detector.detect_image(img)
        except Exception as e2:
            print(f"   依然失败: {e2}")
            sys.exit(1)
    elapsed = (time.time() - t0) * 1000

    print(f"   推理完成，耗时 {elapsed:.1f} ms")
    return fex, img


# ============================================================
# 打印所有特征
# ============================================================

def dump_all_features(fex):
    banner("py-feat 输出结构")
    print(f"  Fex 对象类型: {type(fex).__name__}")
    print(f"  检测到人脸数: {len(fex)}")
    print(f"  检测到的属性: {[a for a in dir(fex) if not a.startswith('_')][:30]}...")

    # ---- AU ----
    banner("面部动作单元 (Action Units)")
    try:
        if hasattr(fex, "aus") and fex.aus is not None:
            print_df("aus", fex.aus)
        else:
            print("  [无 aus 属性]")
    except Exception as e:
        print(f"  aus 读取失败: {e}")

    # ---- 情绪 ----
    banner("情绪分类 (7 类)")
    try:
        if hasattr(fex, "emotions") and fex.emotions is not None:
            print_df("emotions", fex.emotions)
        else:
            print("  [无 emotions 属性]")
    except Exception as e:
        print(f"  emotions 读取失败: {e}")

    # ---- Valence / Arousal ----
    banner("Valence / Arousal")
    try:
        if hasattr(fex, "valence") and fex.valence is not None:
            print(f"  valence: {fex.valence}")
        else:
            print("  [无 valence 属性]")
        if hasattr(fex, "arousal") and fex.arousal is not None:
            print(f"  arousal: {fex.arousal}")
        else:
            print("  [无 arousal 属性]")
    except Exception as e:
        print(f"  读取失败: {e}")

    # ---- 头部姿态 ----
    banner("头部姿态 (Head Pose: pitch, yaw, roll, tx, ty, tz)")
    try:
        if hasattr(fex, "facepose") and fex.facepose is not None:
            print_df("facepose", fex.facepose)
        elif hasattr(fex, "poses") and fex.poses is not None:
            print_df("poses", fex.poses)
        else:
            print("  [无 facepose 属性]")
    except Exception as e:
        print(f"  读取失败: {e}")

    # ---- 视线 ----
    banner("视线 (Gaze)")
    try:
        if hasattr(fex, "gaze") and fex.gaze is not None:
            print_df("gaze", fex.gaze)
        else:
            print("  [无 gaze 属性]")
    except Exception as e:
        print(f"  读取失败: {e}")

    # ---- Blendshapes ----
    banner("Blendshapes (52 维)")
    try:
        if hasattr(fex, "blendshapes") and fex.blendshapes is not None:
            bs = fex.blendshapes
            print(f"  形状: {bs.shape}")
            print(f"  前 10 列: {list(bs.columns)[:10]}")
            print(bs.iloc[:, :10].to_string(max_rows=3))
        else:
            print("  [无 blendshapes 属性]")
    except Exception as e:
        print(f"  读取失败: {e}")

    # ---- Landmarks ----
    banner("面部关键点 (Landmarks)")
    try:
        if hasattr(fex, "landmarks") and fex.landmarks is not None:
            lm = fex.landmarks
            print(f"  形状: {lm.shape}")
            print(f"  类型: {type(lm)}")
            if hasattr(lm, "columns"):
                print(f"  前 6 列: {list(lm.columns)[:6]}")
        else:
            print("  [无 landmarks 属性]")
    except Exception as e:
        print(f"  读取失败: {e}")

    # ---- 其他可用属性 ----
    banner("其他属性扫描")
    for attr in ["input", "faceboxes", "classes", "identity", "detection_confidence"]:
        if hasattr(fex, attr):
            val = getattr(fex, attr)
            print(f"  {attr}: {type(val).__name__}, "
                  f"shape={getattr(val, 'shape', 'N/A')}")


# ============================================================
# 转为可序列化 dict（供后续集成参考）
# ============================================================

def fex_to_dict(fex) -> dict:
    """把 py-feat 输出转为可 JSON 序列化的 dict"""
    out = {}

    def _safe(v):
        """把 DataFrame / ndarray 转 list"""
        try:
            if v is None:
                return None
            if hasattr(v, "values"):
                return v.values.tolist()
            if hasattr(v, "tolist"):
                return v.tolist()
            if isinstance(v, (int, float, str, bool)):
                return v
            return str(v)
        except Exception:
            return None

    for attr in ["aus", "emotions", "valence", "arousal",
                 "facepose", "poses", "gaze", "blendshapes"]:
        if hasattr(fex, attr):
            out[attr] = _safe(getattr(fex, attr))

    return out


# ============================================================
# 可视化
# ============================================================

def draw_result(img, fex):
    """在图片上画人脸框 + 关键信息"""
    vis = img.copy()

    # 人脸框
    try:
        if hasattr(fex, "faceboxes") and fex.faceboxes is not None:
            boxes = fex.faceboxes
            if hasattr(boxes, "values"):
                boxes = boxes.values
            boxes = np.asarray(boxes)
            for box in boxes:
                x1, y1, x2, y2 = [int(v) for v in box[:4]]
                cv2.rectangle(vis, (x1, y1), (x2, y2), (0, 200, 0), 2)
    except Exception as e:
        print(f"  [绘制人脸框失败] {e}")

    return vis


# ============================================================
# 入口
# ============================================================

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", default=DEFAULT_IMAGE,
                        help="测试图片路径")
    parser.add_argument("--device", default="cpu",
                        choices=["cpu", "cuda"],
                        help="推理设备（默认 cpu）")
    parser.add_argument("--no-show", action="store_true",
                        help="不显示窗口")
    parser.add_argument("--save-json", default=None,
                        help="保存特征为 JSON")
    args = parser.parse_args()

    banner("py-feat 环境验证")
    print(f"  图片:   {args.image}")
    print(f"  设备:   {args.device}")
    print(f"  显示:   {'否' if args.no_show else '是'}")

    # ---- 环境信息 ----
    try:
        import feat
        print(f"  py-feat 版本: {getattr(feat, '__version__', '未知')}")
    except Exception:
        pass

    try:
        import torch
        print(f"  PyTorch: {torch.__version__}  "
              f"CUDA可用: {torch.cuda.is_available()}")
    except Exception:
        pass

    # ---- 加载 Detector ----
    detector = load_detector(args.device)

    # ---- 推理 ----
    fex, img = extract_all(detector, Path(args.image))

    # ---- 打印所有特征 ----
    dump_all_features(fex)

    # ---- 保存 JSON ----
    if args.save_json:
        data = fex_to_dict(fex)
        out_path = Path(args.save_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        print(f"\n[保存] JSON 已写入: {out_path}")

    # ---- 可视化 ----
    vis = draw_result(img, fex)
    out_img = Path(args.image).with_name(
        Path(args.image).stem + "_pyfeat.jpg")
    cv2.imwrite(str(out_img), vis)
    print(f"[保存] 可视化图片: {out_img}")

    if not args.no_show:
        try:
            cv2.imshow("py-feat", vis)
            print("[提示] 按任意键关闭窗口")
            cv2.waitKey(0)
            cv2.destroyAllWindows()
        except Exception:
            pass

    banner("验证完成")
    print("  下一步：确认输出字段后，在 cv/affect/extractor.py 中封装")
    print()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[中断]")
    except Exception as e:
        print(f"\n[FATAL] {type(e).__name__}: {e}", file=sys.stderr)
        raise