#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
VisualStateVector —— 视觉状态向量

设计原则：
    1. 可解释：每一维都能映射回"脸上发生了什么"
    2. 低风险：不做绝对情绪结论，只做现象描述
    3. 时间维度：带 timestamp，为滑动窗口统计提供基础
    4. 可序列化：能直接转 dict 供 SSE 推送
    5. 解耦：只定义数据结构，不依赖 py-feat 等具体模型

维度总计：33
    20 AU（原始测量）
     3  头部姿态（原始测量）
     4  派生特征（从 AU 合成的语义化信号）
     2  复合推断（valence / arousal 的估算值）
     4  元信息（timestamp / frame_id / person_name / det_score）
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict
from typing import Optional


# ============================================================
# AU 常量
# ============================================================

# py-feat 输出的 20 个 AU，按固定顺序
AU_COLUMNS = [
    "AU01", "AU02", "AU04", "AU05", "AU06", "AU07", "AU09", "AU10",
    "AU11", "AU12", "AU14", "AU15", "AU17", "AU20", "AU23", "AU24",
    "AU25", "AU26", "AU28", "AU43",
]

# AU 代码 → 属性名（供 extractor 使用）
AU_FIELD_MAP = {
    "AU01": "au01_inner_brow_raise",
    "AU02": "au02_outer_brow_raise",
    "AU04": "au04_brow_lower",
    "AU05": "au05_upper_lid_raise",
    "AU06": "au06_cheek_raise",
    "AU07": "au07_lid_tighten",
    "AU09": "au09_nose_wrinkle",
    "AU10": "au10_upper_lip_raise",
    "AU11": "au11_nasolabial_deep",
    "AU12": "au12_lip_corner_pull",
    "AU14": "au14_dimpler",
    "AU15": "au15_lip_corner_depress",
    "AU17": "au17_chin_raise",
    "AU20": "au20_lip_stretch",
    "AU23": "au23_lip_tighten",
    "AU24": "au24_lip_press",
    "AU25": "au25_lips_part",
    "AU26": "au26_jaw_drop",
    "AU28": "au28_lip_suck",
    "AU43": "au43_eyes_closed",
}

# AU 的人类可读名（供 narrator 生成自然语言时使用）
AU_HUMAN_NAMES = {
    "AU01": "眉毛内侧上抬",
    "AU02": "眉毛外侧上抬",
    "AU04": "眉头下压",
    "AU05": "上眼睑抬升",
    "AU06": "脸颊上抬",
    "AU07": "眼睑收紧",
    "AU09": "皱鼻",
    "AU10": "上唇上抬",
    "AU11": "鼻唇沟加深",
    "AU12": "嘴角上扬",
    "AU14": "酒窝",
    "AU15": "嘴角下压",
    "AU17": "下巴上抬",
    "AU20": "嘴唇拉伸",
    "AU23": "嘴唇收紧",
    "AU24": "嘴唇挤压",
    "AU25": "嘴唇张开",
    "AU26": "下巴下降",
    "AU28": "嘴唇吸吮",
    "AU43": "闭眼",
}


# ============================================================
# 主数据结构
# ============================================================

@dataclass
class VisualStateVector:
    """
    单帧的视觉状态向量。

    数值范围：
        - AU 强度：0.0 ~ 1.0（概率）
        - 头部姿态：度（°）
        - 派生 intensity：0.0 ~ 1.0
        - valence_estimate：-1.0 ~ 1.0（负 ~ 正）
        - arousal_estimate：0.0 ~ 1.0（低 ~ 高）
    """

    # ---------- 元信息 ----------
    timestamp: float = field(default_factory=time.time)
    frame_id: int = 0
    person_name: Optional[str] = None          # 可选：关联到具体人
    face_bbox: Optional[tuple] = None          # (x1, y1, x2, y2)
    det_score: float = 1.0                     # 人脸检测置信度

    # ---------- 20 个面部动作单元 ----------
    au01_inner_brow_raise: float = 0.0         # 内侧眉毛上抬（悲伤/担忧）
    au02_outer_brow_raise: float = 0.0         # 外侧眉毛上抬（惊讶）
    au04_brow_lower: float = 0.0               # 眉头下压（生气/专注）
    au05_upper_lid_raise: float = 0.0          # 上眼睑抬升（惊讶/警觉）
    au06_cheek_raise: float = 0.0              # 脸颊上抬（真笑）
    au07_lid_tighten: float = 0.0              # 眼睑收紧（紧张/严肃）
    au09_nose_wrinkle: float = 0.0             # 皱鼻（厌恶）
    au10_upper_lip_raise: float = 0.0          # 上唇上抬（厌恶）
    au11_nasolabial_deep: float = 0.0          # 鼻唇沟加深
    au12_lip_corner_pull: float = 0.0          # 嘴角上扬（笑）
    au14_dimpler: float = 0.0                  # 酒窝
    au15_lip_corner_depress: float = 0.0       # 嘴角下压（悲伤）
    au17_chin_raise: float = 0.0               # 下巴上抬（倔强/抿嘴）
    au20_lip_stretch: float = 0.0              # 嘴唇拉伸（恐惧）
    au23_lip_tighten: float = 0.0              # 嘴唇收紧
    au24_lip_press: float = 0.0                # 嘴唇挤压
    au25_lips_part: float = 0.0                # 嘴唇张开
    au26_jaw_drop: float = 0.0                 # 下巴下降（张嘴）
    au28_lip_suck: float = 0.0                 # 嘴唇吸吮
    au43_eyes_closed: float = 0.0              # 闭眼

    # ---------- 3 个头部姿态（单位：度） ----------
    head_pitch: float = 0.0                    # 低头(-) / 抬头(+)
    head_roll: float = 0.0                     # 向左倾(-) / 向右倾(+)
    head_yaw: float = 0.0                      # 转头，向左(-) / 向右(+)

    # ---------- 4 个派生特征 ----------
    smile_intensity: float = 0.0               # 笑容强度（AU12 + AU06）
    brow_tension: float = 0.0                  # 眉毛紧张度（AU04 + AU07）
    eye_openness: float = 0.0                  # 眼睛开度（AU05 - AU43）
    mouth_openness: float = 0.0                # 嘴巴开度（AU25 + AU26）

    # ---------- 2 个复合推断 ----------
    valence_estimate: float = 0.0              # -1.0 ~ 1.0，情绪价（负 ~ 正）
    arousal_estimate: float = 0.0              # 0.0 ~ 1.0，唤醒度（低 ~ 高）

    # ---------- 附加诊断（可选，默认不算入向量维度）----------
    face_quality: float = 1.0                  # 综合质量分（0~1）

    # ========================================================
    # 派生特征计算
    # ========================================================

    def compute_derived(self) -> "VisualStateVector":
        """
        基于当前 AU 值计算派生特征和复合推断。
        通常由 extractor 在填充 AU 后调用。
        """
        # ---- smile_intensity ----
        # AU12 是微笑主信号，AU06 区分"真笑"和"礼貌性笑"
        self.smile_intensity = _clip01(
            0.7 * self.au12_lip_corner_pull + 0.3 * self.au06_cheek_raise
        )

        # ---- brow_tension ----
        # AU04 眉间皱，AU07 眼睑收紧
        self.brow_tension = _clip01(
            0.6 * self.au04_brow_lower + 0.4 * self.au07_lid_tighten
        )

        # ---- eye_openness ----
        # AU05 抬升 + 正常睁眼基线 0.5 - AU43 闭眼
        self.eye_openness = _clip01(
            0.5 + self.au05_upper_lid_raise - self.au43_eyes_closed
        )

        # ---- mouth_openness ----
        # AU25 唇部分开，AU26 下巴下降
        self.mouth_openness = _clip01(
            0.6 * self.au25_lips_part + 0.4 * self.au26_jaw_drop
        )

        # ---- valence_estimate ----
        # 正信号：嘴角上扬 + 脸颊上抬 + 酒窝
        positive = (
            self.au12_lip_corner_pull
            + self.au06_cheek_raise
            + self.au14_dimpler
        ) / 3.0
        # 负信号：嘴角下压 + 眉头下压 + 下巴上抬（抿嘴）
        negative = (
            self.au15_lip_corner_depress
            + self.au04_brow_lower
            + self.au17_chin_raise
        ) / 3.0
        self.valence_estimate = float(max(-1.0, min(1.0, positive - negative)))

        # ---- arousal_estimate ----
        # 高唤醒：睁眼、张嘴、眉头下压、眼睑收紧同时出现
        active = (
            self.au05_upper_lid_raise
            + self.au26_jaw_drop
            + self.au04_brow_lower
            + self.au07_lid_tighten
        ) / 4.0
        # 低唤醒：闭眼、面部松弛
        passive = (
            self.au43_eyes_closed
            + (1.0 - self.au05_upper_lid_raise) * 0.5
        ) / 1.5
        self.arousal_estimate = _clip01(0.5 + 0.5 * (active - passive))

        return self

    # ========================================================
    # 序列化
    # ========================================================

    def to_dict(self, include_au: bool = True) -> dict:
        """
        转成可 JSON 序列化的 dict。
        include_au=False 时只输出派生特征 + 复合推断，适合 SSE 推送。
        """
        d = asdict(self)
        # tuple → list，方便 JSON
        if d.get("face_bbox") is not None:
            d["face_bbox"] = list(d["face_bbox"])

        if not include_au:
            # 精简模式：去掉 20 个 AU 的原始值
            for col in AU_COLUMNS:
                d.pop(AU_FIELD_MAP[col], None)

        return d

    @classmethod
    def from_dict(cls, d: dict) -> "VisualStateVector":
        """从 dict 恢复"""
        # face_bbox list → tuple
        if d.get("face_bbox") is not None:
            d = dict(d)
            d["face_bbox"] = tuple(d["face_bbox"])
        # 只保留 dataclass 认识的字段
        valid = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in d.items() if k in valid}
        return cls(**filtered)

    # ========================================================
    # 便捷访问
    # ========================================================

    def get_au(self, au_code: str) -> float:
        """按 AU 代码读取值，如 get_au('AU12')"""
        field_name = AU_FIELD_MAP.get(au_code)
        if field_name is None:
            raise KeyError(f"未知的 AU 代码: {au_code}")
        return getattr(self, field_name)

    def set_au(self, au_code: str, value: float) -> None:
        """按 AU 代码设置值"""
        field_name = AU_FIELD_MAP.get(au_code)
        if field_name is None:
            raise KeyError(f"未知的 AU 代码: {au_code}")
        setattr(self, field_name, _clip01(value))

    def au_vector(self) -> list[float]:
        """返回 20 维 AU 向量（按 AU_COLUMNS 顺序）"""
        return [self.get_au(code) for code in AU_COLUMNS]

    def is_empty(self) -> bool:
        """判断是否为空向量（未检测到人脸、或值异常）"""
        import math

        # det_score 无效 → 空
        if self.det_score is None:
            return True
        try:
            if math.isnan(self.det_score) or math.isinf(self.det_score):
                return True
            if self.det_score <= 0.01:
                return True
        except (TypeError, ValueError):
            return True

        aus = self.au_vector()
        if not aus:
            return True

        # 所有 AU 都是 0 → 空
        if all(v == 0.0 for v in aus):
            return True

        # 所有 AU 都是 1.0 附近 → 异常（黑图/无脸情况）
        if all(v >= 0.99 for v in aus):
            return True

        # AU 里含有 nan → 空
        for v in aus:
            if isinstance(v, float) and math.isnan(v):
                return True

        return False

    # ========================================================
    # 描述（给日志/调试用）
    # ========================================================

    def summary(self) -> str:
        """一行摘要，用于日志"""
        parts = []
        if self.person_name:
            parts.append(f"person={self.person_name}")
        parts.append(f"fid={self.frame_id}")
        parts.append(f"valence={self.valence_estimate:+.2f}")
        parts.append(f"arousal={self.arousal_estimate:.2f}")
        if self.smile_intensity > 0.3:
            parts.append(f"smile={self.smile_intensity:.2f}")
        if self.brow_tension > 0.3:
            parts.append(f"brow={self.brow_tension:.2f}")
        return "  ".join(parts)

    def top_aus(self, n: int = 5, threshold: float = 0.3) -> list[tuple[str, float, str]]:
        """
        返回当前最强的前 n 个 AU。
        返回：[(code, value, human_name), ...]
        """
        pairs = [(code, self.get_au(code)) for code in AU_COLUMNS]
        pairs = [(c, v) for c, v in pairs if v >= threshold]
        pairs.sort(key=lambda x: x[1], reverse=True)
        return [(c, v, AU_HUMAN_NAMES.get(c, c)) for c, v in pairs[:n]]


# ============================================================
# 工具函数
# ============================================================

def _clip01(v: float) -> float:
    """裁剪到 [0, 1]"""
    return float(max(0.0, min(1.0, v)))


# ============================================================
# 空向量工厂
# ============================================================

def empty_vector(frame_id: int = 0, timestamp: Optional[float] = None) -> VisualStateVector:
    """生成一个空向量（未检测到人脸时使用）"""
    return VisualStateVector(
        timestamp=timestamp if timestamp is not None else time.time(),
        frame_id=frame_id,
        det_score=0.0,
    )


# ============================================================
# 自测
# ============================================================

if __name__ == "__main__":
    print("=" * 78)
    print(" VisualStateVector 自测")
    print("=" * 78)

    # 模拟 py-feat 的典型输出（用你之前实测的数据）
    v = VisualStateVector(
        timestamp=time.time(),
        frame_id=1234,
        person_name="测试对象",
        det_score=0.91,
        au01_inner_brow_raise=0.454,
        au02_outer_brow_raise=0.140,
        au04_brow_lower=0.462,
        au05_upper_lid_raise=0.292,
        au06_cheek_raise=0.355,
        au07_lid_tighten=0.0,
        au09_nose_wrinkle=0.327,
        au10_upper_lip_raise=0.076,
        au11_nasolabial_deep=1.0,
        au12_lip_corner_pull=0.192,
        au14_dimpler=0.307,
        au15_lip_corner_depress=0.123,
        au17_chin_raise=0.449,
        au20_lip_stretch=0.0,
        au23_lip_tighten=0.545,
        au24_lip_press=0.721,
        au25_lips_part=0.102,
        au26_jaw_drop=0.082,
        au28_lip_suck=0.049,
        au43_eyes_closed=0.453,
        head_pitch=-38.3,
        head_roll=-12.2,
        head_yaw=-1.2,
    )
    v.compute_derived()

    print(f"\n[摘要] {v.summary()}")

    print(f"\n[派生特征]")
    print(f"  smile_intensity:    {v.smile_intensity:.3f}")
    print(f"  brow_tension:       {v.brow_tension:.3f}")
    print(f"  eye_openness:       {v.eye_openness:.3f}")
    print(f"  mouth_openness:     {v.mouth_openness:.3f}")

    print(f"\n[复合推断]")
    print(f"  valence_estimate:   {v.valence_estimate:+.3f}")
    print(f"  arousal_estimate:   {v.arousal_estimate:.3f}")

    print(f"\n[Top 5 AU]")
    for code, val, name in v.top_aus(5, threshold=0.3):
        print(f"  {code} ({name}): {val:.3f}")

    print(f"\n[AU 向量长度] {len(v.au_vector())}")

    print(f"\n[序列化（精简）]")
    d = v.to_dict(include_au=False)
    import json
    print(json.dumps(d, ensure_ascii=False, indent=2, default=str))

    print(f"\n[序列化（完整）]")
    d_full = v.to_dict(include_au=True)
    print(f"  字段总数: {len(d_full)}")

    print(f"\n[反序列化]")
    v2 = VisualStateVector.from_dict(d_full)
    print(f"  恢复后摘要: {v2.summary()}")
    print(f"  AU12 一致: {abs(v.get_au('AU12') - v2.get_au('AU12')) < 1e-9}")
    print(f"  valence 一致: {abs(v.valence_estimate - v2.valence_estimate) < 1e-9}")

    print(f"\n[空向量]")
    e = empty_vector(frame_id=1)
    print(f"  is_empty: {e.is_empty()}")
    print(f"  摘要: {e.summary()}")

    print(f"\n[自测完成]")