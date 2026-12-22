"""图像工具：PIL 中文绘制"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont


# 常见 Windows 中文字体（按优先级）
_FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyh.ttc",      # 微软雅黑
    r"C:\Windows\Fonts\msyhbd.ttc",    # 微软雅黑粗体
    r"C:\Windows\Fonts\simhei.ttf",    # 黑体
    r"C:\Windows\Fonts\simsun.ttc",    # 宋体
    r"C:\Windows\Fonts\Deng.ttf",      # 等线
]


@lru_cache(maxsize=16)
def _load_font(size: int) -> ImageFont.FreeTypeFont:
    for p in _FONT_CANDIDATES:
        if Path(p).exists():
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                continue
    # 兜底
    return ImageFont.load_default()


def draw_text_cn(img_bgr: np.ndarray, text: str, pos: tuple[int, int],
                 font_size: int = 20, color: tuple[int, int, int] = (255, 255, 255),
                 bg_color: tuple[int, int, int] | None = None,
                 padding: int = 4) -> np.ndarray:
    """
    在 BGR 图像上绘制中文。
    - pos: 文字左上角位置 (x, y)
    - color: 文字颜色 (B, G, R)
    - bg_color: 背景色；None 表示不画背景
    """
    if not text:
        return img_bgr

    img_pil = Image.fromarray(cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB))
    draw = ImageDraw.Draw(img_pil)
    font = _load_font(font_size)

    # 计算文字尺寸
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]

    x, y = pos
    if bg_color is not None:
        rgb_bg = (bg_color[2], bg_color[1], bg_color[0])
        draw.rectangle(
            [x - padding, y - padding, x + tw + padding, y + th + padding],
            fill=rgb_bg,
        )

    rgb_fg = (color[2], color[1], color[0])
    draw.text((x, y), text, font=font, fill=rgb_fg)

    return cv2.cvtColor(np.array(img_pil), cv2.COLOR_RGB2BGR)