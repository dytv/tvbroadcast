"""生成信号流向图（PIL 绘制，避免生成式图片里的文字错字）。

输出 docs/signal-flow.png
"""

from __future__ import annotations

import math
import os

from PIL import Image, ImageDraw, ImageFont

W, H = 1760, 1040
BG = (12, 15, 20)
BOX = (26, 31, 40)
BOX2 = (20, 28, 38)
LINE = (60, 70, 86)
TXT = (232, 238, 246)
DIM = (150, 162, 178)
ACC = (47, 155, 255)
RED = (232, 48, 48)
GRN = (31, 191, 99)
YEL = (255, 176, 58)

BOLD = "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"
REG = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
if not os.path.exists(BOLD):
    BOLD = "C:/Windows/Fonts/msyhbd.ttc"
    REG = "C:/Windows/Fonts/msyh.ttc"

img = Image.new("RGB", (W, H), BG)
d = ImageDraw.Draw(img)


def f(size, bold=True):
    return ImageFont.truetype(BOLD if bold else REG, size)


def box(x, y, w, h, title, sub="", color=LINE, fill=BOX, tsize=22, ssize=15):
    d.rounded_rectangle([x, y, x + w, y + h], radius=10, fill=fill, outline=color, width=2)
    ty = y + (16 if sub else (h - tsize) / 2 - 4)
    tw = d.textlength(title, font=f(tsize))
    d.text((x + (w - tw) / 2, ty), title, font=f(tsize), fill=TXT)
    if sub:
        for i, ln in enumerate(sub.split("\n")):
            sw = d.textlength(ln, font=f(ssize, False))
            d.text((x + (w - sw) / 2, ty + tsize + 10 + i * (ssize + 6)),
                   ln, font=f(ssize, False), fill=DIM)


def line(x1, y1, x2, y2, color=ACC, width=3):
    d.line([x1, y1, x2, y2], fill=color, width=width)


def arrow(x1, y1, x2, y2, color=ACC, width=3):
    line(x1, y1, x2, y2, color, width)
    ang = math.atan2(y2 - y1, x2 - x1)
    L = 13
    for s in (-0.42, 0.42):
        line(x2, y2, x2 - L * math.cos(ang - s), y2 - L * math.sin(ang - s), color, width)


d.text((50, 30), "八路直播导播系统 · 信号链路", font=f(32), fill=TXT)
d.text((50, 76), "4×SDI 采集卡 + 2×视频播放 + 2×网络流  →  切换 / 包装  →  录制 + RTMP 推流",
       font=f(18, False), fill=DIM)

# ---------- 第一列：8 路输入 ----------
col1_x, col1_w = 50, 330
rows = [
    ("SDI 1", "/dev/video0 · YUYV 1080p25", RED),
    ("SDI 2", "/dev/video2 · YUYV 1080p25", RED),
    ("SDI 3", "/dev/video4 · YUYV 1080p25", RED),
    ("SDI 4", "/dev/video6 · YUYV 1080p25", RED),
    ("播放 1", "vtr1.mp4 · 暂停 / 定位 / 重播", YEL),
    ("播放 2", "vtr2.mp4 · 暂停 / 定位 / 重播", YEL),
    ("网络 1", "RTSP / RTMP 拉流", GRN),
    ("网络 2", "RTSP / RTMP 拉流", GRN),
]
y0, gap, bh = 146, 6, 72
centers = []
for i, (t, s, c) in enumerate(rows):
    y = y0 + i * (bh + gap)
    box(col1_x, y, col1_w, bh, t, s, color=c, fill=BOX2, tsize=19, ssize=14)
    centers.append(y + bh / 2)
col1_bottom = y0 + len(rows) * (bh + gap) - gap

# ---------- 汇集母线 ----------
x_bus = col1_x + col1_w + 30
for cy in centers:
    line(col1_x + col1_w + 2, cy, x_bus, cy, ACC, 2)
line(x_bus, centers[0], x_bus, centers[-1], ACC, 2)

# ---------- 第二列：解码 ----------
col2_x, col2_y, col2_w, col2_h = 470, 300, 230, 140
box(col2_x, col2_y, col2_w, col2_h, "FFmpeg 解码", "8 路独立进程\nBGR24 + PCM", tsize=21, ssize=14)
arrow(x_bus, (centers[0] + centers[-1]) / 2, col2_x - 6, col2_y + col2_h / 2)

# ---------- 第三列：合成引擎 ----------
col3_x, col3_y, col3_w, col3_h = 760, 150, 340, 480
d.rounded_rectangle([col3_x, col3_y, col3_x + col3_w, col3_y + col3_h], radius=10,
                    fill=(15, 25, 39), outline=ACC, width=2)
d.text((col3_x + 24, col3_y + 18), "Python 合成引擎", font=f(24), fill=TXT)
items = ["· 25fps 定时出帧，只取最新帧",
         "· PVW / PGM 双总线 + Tally",
         "· 转场 CUT / MIX / DIP / WIPE",
         "· FTB 淡黑",
         "· 键控：台标 / 人名条 / 字幕",
         "· 断流自动垫 NO SIGNAL 片",
         "· 音频 20ms 混音，跟随 PGM"]
yy = col3_y + 66
for t in items:
    d.text((col3_x + 24, yy), t, font=f(17, False), fill=(206, 216, 230))
    yy += 44
d.text((col3_x + 24, col3_y + col3_h - 74), "帧缓冲丢弃旧帧：单路卡顿不影响出图",
       font=f(14, False), fill=DIM)
arrow(col2_x + col2_w + 6, col2_y + col2_h / 2, col3_x - 6, col2_y + col2_h / 2)

# ---------- 第四列：编码 ----------
col4_x, col4_w = 1160, 230
box(col4_x, 180, col4_w, 92, "x264 编码", "1280×720 @25   4Mbps", color=YEL, tsize=20, ssize=14)
box(col4_x, 300, col4_w, 92, "AAC 编码", "48kHz 立体声 192k", color=YEL, tsize=20, ssize=14)
box(col4_x, 430, col4_w, 92, "MPEG-TS 封装", "断电不坏，停机转 MP4", tsize=20, ssize=14)
arrow(col3_x + col3_w + 6, 260, col4_x - 6, 226)
arrow(col3_x + col3_w + 6, 400, col4_x - 6, 346)
arrow(col4_x + col4_w / 2, 392, col4_x + col4_w / 2, 428)

# ---------- 输出 ----------
col5_x = 1490
box(col5_x, 430, 220, 92, "本地录制", "recordings/PROGRAM_*.mp4", color=GRN, tsize=20, ssize=14)
box(col5_x, 570, 220, 92, "RTMP 推流", "对外直播平台", color=RED, tsize=20, ssize=14)
arrow(col4_x + col4_w + 6, 476, col5_x - 6, 476)
line(col4_x + col4_w + 6, 476, 1440, 476)
line(1440, 476, 1440, 616)
arrow(1440, 616, col5_x - 6, 616)

# ---------- 底部：导播台 ----------
by = col1_bottom + 46
box(50, by, 1060, 96,
    "浏览器导播台   http://192.168.20.102:8765        （局域网任意电脑，无需装客户端）",
    "PVW/PGM 监视 · MJPEG 多画面 · Tally · 转场 · 字幕 · 播放控制 · 推流地址",
    color=ACC, fill=(15, 25, 39), tsize=21, ssize=15)
d.text((50, col1_bottom + 14), "采集卡：PL330B 四通道 (V4L2)  ·  音频走 ALSA hw:1~4,0",
       font=f(14, False), fill=DIM)

d.text((50, H - 58), "延迟预算  采集 30~60ms + 引擎 40ms + 编码 60~120ms  ≈  端到端 150~250ms",
       font=f(17, False), fill=(110, 122, 138))
d.text((50, H - 30), "资源实测  i5-2400 / 4 线程：6 路实时信号 + 720p 编码，出帧超时率 < 1%",
       font=f(17, False), fill=(110, 122, 138))

os.makedirs("docs", exist_ok=True)
out = "docs/signal-flow.png"
img.save(out)
print("已生成", out, img.size)