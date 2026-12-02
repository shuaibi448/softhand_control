"""生成应用图标 gesture_hand/web/app.ico（四指机器手砖块，与界面品牌图标同形）。

窗口/任务栏图标与快捷方式都引用这一个文件；改了界面品牌 SVG 后重跑本脚本保持一致：
    python -s -X utf8 -B tools/make_app_icon.py
"""
from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "gesture_hand" / "web" / "app.ico"

S = 48                       # viewBox 24 → 1152px 高清绘制，再缩小抗锯齿
W = 24 * S
WHITE = (255, 255, 255, 255)
ACCENT = (79, 110, 247, 255)  # 亮色主题 Accent #4F6EF7

img = Image.new("RGBA", (W, W), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
d.rounded_rectangle((0, 0, W - 1, W - 1), radius=int(W * 0.21), fill=ACCENT)

lw = int(1.9 * S)
cap = lw // 2


def pt(x, y):
    return (x * S, y * S)


def dot(x, y):
    x0, y0 = pt(x, y)
    d.ellipse((x0 - cap, y0 - cap, x0 + cap, y0 + cap), fill=WHITE)


def seg(x1, y1, x2, y2):
    d.line((pt(x1, y1), pt(x2, y2)), fill=WHITE, width=lw)
    dot(x1, y1)
    dot(x2, y2)


def arcseg(cx, cy, r, start, end):
    d.arc((*pt(cx - r, cy - r), *pt(cx + r, cy + r)), start=start, end=end,
          fill=WHITE, width=lw)
    for a in (start, end):
        rad = math.radians(a)
        dot(cx + r * math.cos(rad), cy + r * math.sin(rad))


# 三根扇形手指 + 拇指（与 index.html 品牌图标同一路径，四指：拇指+食指+中指+无名指）
seg(8.8, 12.9, 7.6, 4.8)
seg(12.3, 12.9, 12.3, 3.4)
seg(15.9, 12.9, 16.8, 4.8)
seg(7.8, 14.2, 5.2, 12.2)
# 掌：上边 → 右侧 → 右下弧 → 下边 → 左下弧 → 左侧
seg(7.8, 12.6, 17.4, 12.6)
seg(17.4, 12.6, 17.4, 15.0)
arcseg(13.4, 15.0, 4, 0, 90)
seg(13.4, 19.0, 11.8, 19.0)
arcseg(11.8, 15.0, 4, 90, 180)
seg(7.8, 15.0, 7.8, 12.6)
# 机械腕口
seg(9.6, 19.0, 9.6, 20.8)
seg(9.6, 20.8, 14.4, 20.8)
seg(14.4, 20.8, 14.4, 19.0)

img = img.resize((256, 256), Image.LANCZOS)
OUT.parent.mkdir(parents=True, exist_ok=True)
img.save(OUT, sizes=[(256, 256), (64, 64), (48, 48), (32, 32), (16, 16)])
print(f"OK {OUT}")
