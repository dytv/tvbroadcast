"""画面包装：台标、字幕条（下三分之一）、时钟、无信号垫片。

所有图形都预渲染成 RGBA 图层，每帧只对图层所在的小矩形做 alpha 混合，
避免 720p 全画幅浮点运算，25fps 下 CPU 占用可以忽略。
"""

from __future__ import annotations

import os

import numpy as np
from PIL import Image, ImageDraw, ImageFont

_BOLD = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Bold.otf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/simhei.ttf",
]
_REGULAR = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
]

ACCENT = (0, 176, 255)
DARK = (10, 22, 40)

# 可选字体族（导播可切换）
_FAMILIES = {
    "hei": ["/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
            "C:/Windows/Fonts/msyhbd.ttc"],
    "light": ["/usr/share/fonts/opentype/noto/NotoSansCJK-Light.ttc",
              "/usr/share/fonts/opentype/noto/NotoSansCJK-DemiLight.ttc",
              "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
              "C:/Windows/Fonts/msyh.ttc"],
    "song": ["/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",
             "/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc",
             "/usr/share/fonts/truetype/arphic/uming.ttc",
             "C:/Windows/Fonts/simsun.ttc"],
    "kai": ["/usr/share/fonts/truetype/arphic/ukai.ttc",
            "C:/Windows/Fonts/simkai.ttf"],
}


def parse_color(value, default=(255, 255, 255)):
    """'#rrggbb' / '#rgb' / 'rgb(r,g,b)' -> (r,g,b)，容错返回 default。"""
    try:
        s = str(value).strip()
        if s.startswith("#"):
            s = s[1:]
            if len(s) == 3:
                s = "".join(c * 2 for c in s)
            return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))
        if s.startswith("rgb"):
            nums = s[s.find("(") + 1:s.find(")")].split(",")
            return tuple(max(0, min(255, int(float(n)))) for n in nums[:3])
    except Exception:
        pass
    return default


def _find(paths, override=None):
    if override and os.path.exists(override):
        return override
    for p in paths:
        if os.path.exists(p):
            return p
    return None


class Graphics:
    def __init__(self, w, h, cfg=None):
        cfg = cfg or {}
        self.w = w
        self.h = h
        self.bold_path = _find(_BOLD, cfg.get("font_bold"))
        self.reg_path = _find(_REGULAR, cfg.get("font_regular")) or self.bold_path
        self._fonts = {}
        self._logo = None          # (rgb_f, a_f, x, y)
        self._l3 = None            # (rgb_f, a_f)
        self._l3_key = None
        self._clock = None
        self._clock_key = None
        self._sub = None
        self._sub_key = None
        self._l3_top = None
        self._slate = None
        self._slate_key = None
        self.logo_h = int(cfg.get("logo_height", 60))
        self.logo_margin = int(cfg.get("logo_margin", 40))
        self.l3_w = 1040
        self.l3_h = 156
        self._blocks = {}
        self._logo_img = None

    # ---------------- 字体 ----------------
    def font(self, size, bold=True):
        key = (size, bold)
        if key not in self._fonts:
            path = self.bold_path if bold else self.reg_path
            try:
                self._fonts[key] = ImageFont.truetype(path, size)
            except Exception:
                self._fonts[key] = ImageFont.load_default()
        return self._fonts[key]

    def font_of(self, family, size, bold=True):
        """可选字体族：hei 黑体 / light 细黑 / song 宋体 / kai 楷体。"""
        key = ("fam", family, size, bold)
        if key not in self._fonts:
            path = _find(_FAMILIES.get(family, _FAMILIES["hei"]), self.bold_path if bold else None)
            try:
                self._fonts[key] = ImageFont.truetype(path, size) if path else self.font(size, bold)
            except Exception:
                self._fonts[key] = self.font(size, bold)
        return self._fonts[key]

    # ---------------- 图层工具 ----------------
    @staticmethod
    def _to_layer(img):
        arr = np.asarray(img, dtype=np.float32)
        rgb = arr[..., [2, 1, 0]]     # PIL 是 RGB，合成帧是 BGR
        a = arr[..., 3:4] / 255.0
        return rgb, a

    def load_logo(self, path):
        if not path or not os.path.exists(path):
            self._logo = None
            return False
        try:
            im = Image.open(path).convert("RGBA")
        except Exception:
            self._logo = None
            return False
        ratio = self.logo_h / im.height
        im = im.resize((max(1, int(im.width * ratio)), self.logo_h), Image.LANCZOS)
        self._logo_img = Image.open(path).convert("RGBA") if path and os.path.exists(path) else None
        rgb, a = self._to_layer(im)
        x = self.w - im.width - self.logo_margin
        y = self.logo_margin
        self._logo = (rgb, a, x, y)
        return True

    def build_l3(self, title, subtitle):
        key = (title, subtitle)
        if key == self._l3_key and self._l3 is not None:
            return self._l3
        W, H = self.l3_w, self.l3_h
        img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        # 主条
        d.rounded_rectangle([0, 0, W, H], radius=8, fill=DARK + (218,))
        # 左侧强调条
        d.rounded_rectangle([0, 0, 14, H], radius=8, fill=ACCENT + (255,))
        # 顶部细线
        d.line([(14, 0), (W, 0)], fill=ACCENT + (140,), width=2)
        title = (title or "").strip()
        subtitle = (subtitle or "").strip()
        if title:
            d.text((40, 20), title, font=self.font(50, True), fill=(255, 255, 255, 255))
        if subtitle:
            d.text((42, 96), subtitle, font=self.font(30, False), fill=(176, 200, 224, 255))
        self._l3 = self._to_layer(img)
        self._l3_key = key
        return self._l3

    def build_subtitle(self, text):
        """底部居中字幕：单行自动缩字号，深色底衬，保证任何画面上都看得清。"""
        if text == self._sub_key and self._sub is not None:
            return self._sub
        text = (text or "").strip()
        if not text:
            self._sub = None
            self._sub_key = text
            return None
        size = int(self.h * 0.062)  # 720p 下约 45px
        max_w = int(self.w * 0.86)
        while size > 20:
            font = self.font(size, True)
            tmp = ImageDraw.Draw(Image.new("RGBA", (8, 8)))
            box = tmp.textbbox((0, 0), text, font=font)
            if box[2] - box[0] <= max_w:
                break
            size -= 4
        font = self.font(size, True)
        tmp = ImageDraw.Draw(Image.new("RGBA", (8, 8)))
        box = tmp.textbbox((0, 0), text, font=font)
        tw = box[2] - box[0]
        th = box[3] - box[1]
        pad_x, pad_y = 26, 14
        img = Image.new("RGBA", (tw + pad_x * 2, th + pad_y * 2), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle([0, 0, img.width, img.height], radius=6, fill=(0, 0, 0, 150))
        d.text((pad_x - box[0], pad_y - box[1]), text, font=font, fill=(255, 255, 255, 255))
        self._sub = self._to_layer(img)
        self._sub_key = text
        return self._sub

    def build_clock(self, text):
        if text == self._clock_key and self._clock is not None:
            return self._clock
        font = self.font(36, True)
        tmp = Image.new("RGBA", (10, 10))
        d = ImageDraw.Draw(tmp)
        box = d.textbbox((0, 0), text, font=font)
        w = box[2] - box[0] + 36
        h = box[3] - box[1] + 24
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle([0, 0, w, h], radius=6, fill=(0, 0, 0, 132))
        d.text((18, 10), text, font=font, fill=(240, 246, 255, 255))
        self._clock = self._to_layer(img)
        self._clock_key = text
        return self._clock

    # ---------------- 字幕槽位 ----------------
    def build_text_block(self, text, size, color, family, bg=True):
        """一个文字块（带半透明底衬），供 9 个槽位复用。"""
        text = (text or "").strip()
        if not text:
            return None
        key = ("blk", text, int(size), tuple(color), family, bool(bg))
        if key in self._blocks:
            return self._blocks[key]
        size = max(10, int(size))
        font = self.font_of(family, size)
        tmp = ImageDraw.Draw(Image.new("RGBA", (8, 8)))
        box = tmp.textbbox((0, 0), text, font=font)
        tw, th = box[2] - box[0], box[3] - box[1]
        pad_x, pad_y = int(size * 0.55), int(size * 0.30)
        img = Image.new("RGBA", (max(1, tw + pad_x * 2), max(1, th + pad_y * 2)), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        if bg:
            d.rounded_rectangle([0, 0, img.width - 1, img.height - 1], radius=6, fill=(0, 0, 0, 150))
        d.text((pad_x - box[0], pad_y - box[1]), text, font=font, fill=tuple(color) + (255,))
        if len(self._blocks) > 80:
            self._blocks.clear()
        self._blocks[key] = self._to_layer(img)
        return self._blocks[key]

    def logo_layer(self, height):
        if self._logo_img is None:
            return None
        key = ("logo", int(height))
        if key in self._blocks:
            return self._blocks[key]
        im = self._logo_img
        im = im.resize((max(1, int(im.width * height / im.height)), int(height)), Image.LANCZOS)
        self._blocks[key] = self._to_layer(im)
        return self._blocks[key]

    def place(self, anchor, w, h, dx=0, dy=0):
        """按锚点算出左上角坐标，再叠加导播微调偏移。"""
        m = 40
        if anchor == "TL":
            x, y = m, m
        elif anchor == "TR":
            x, y = self.w - w - m, m
        elif anchor == "BL":
            x, y = m, self.h - h - m
        elif anchor == "BR":
            x, y = self.w - w - m, self.h - h - m
        elif anchor == "MT":
            x, y = (self.w - w) // 2, 46
        elif anchor == "MC":
            x, y = (self.w - w) // 2, self.h - h - 96
        elif anchor == "FS1":
            x, y = (self.w - w) // 2, self.h // 2 - h - 12
        elif anchor == "FS2":
            x, y = (self.w - w) // 2, self.h // 2 + 12
        else:
            x, y = m, m
        return int(x + dx), int(y + dy)

    def build_slate(self, label, tc):
        key = (label, tc)
        if key == self._slate_key and self._slate is not None:
            return self._slate
        img = Image.new("RGB", (self.w, self.h), (14, 16, 20))
        d = ImageDraw.Draw(img)
        cx, cy = self.w // 2, self.h // 2
        for i in range(0, self.w, 96):  # 斜纹底
            d.line([(i, 0), (i - self.h, self.h)], fill=(20, 23, 29), width=3)
        d.rectangle([0, 0, self.w - 1, self.h - 1], outline=(70, 78, 92), width=3)
        d.text((cx - 120, cy - 90), "NO SIGNAL", font=self.font(58, True), fill=(190, 198, 210))
        d.text((cx - 120, cy - 10), str(label), font=self.font(38, False), fill=(140, 150, 168))
        d.text((cx - 120, cy + 50), str(tc), font=self.font(30, False), fill=(96, 106, 124))
        self._slate = np.array(img, dtype=np.uint8)
        self._slate_key = key
        return self._slate

    # ---------------- 混合 ----------------
    def image_layer(self, path, fit="full", height=None):
        """把一张图做成叠加层：full 铺满裁切 / contain 整幅放进画面 / custom 指定高度。"""
        p = path if os.path.isabs(path) else os.path.join(os.getcwd(), path)
        if not os.path.isfile(p):
            return None
        try:
            mtime = os.path.getmtime(p)
        except OSError:
            mtime = 0
        key = ("img", p, round(mtime, 3), fit, height)
        if key in self._blocks:
            return self._blocks[key]
        try:
            im = Image.open(p).convert("RGBA")
        except Exception:
            return None
        W, H = self.w, self.h
        if fit == "full":
            s = max(W / im.width, H / im.height)
            nw, nh = max(1, int(im.width * s + 0.5)), max(1, int(im.height * s + 0.5))
            im = im.resize((nw, nh), Image.LANCZOS)
            im = im.crop(((nw - W) // 2, (nh - H) // 2, (nw - W) // 2 + W, (nh - H) // 2 + H))
        elif fit == "contain":
            s = min(W / im.width, H / im.height)
            im = im.resize((max(1, int(im.width * s)), max(1, int(im.height * s))), Image.LANCZOS)
        else:
            h = max(40, int(height or 360))
            im = im.resize((max(1, int(im.width * h / im.height)), h), Image.LANCZOS)
        layer = self._to_layer(im)
        if len(self._blocks) > 40:
            self._blocks.clear()
        self._blocks[key] = layer
        return layer

    def blend(self, frame, layer, x, y, opacity=1.0):
        rgb, a = layer
        lh, lw = a.shape[0], a.shape[1]
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(self.w, x + lw), min(self.h, y + lh)
        if x1 <= x0 or y1 <= y0 or opacity <= 0:
            return
        sx, sy = x0 - x, y0 - y
        sub_a = a[sy:sy + (y1 - y0), sx:sx + (x1 - x0)]
        if opacity < 1.0:
            sub_a = sub_a * opacity
        sub_rgb = rgb[sy:sy + (y1 - y0), sx:sx + (x1 - x0)]
        region = frame[y0:y1, x0:x1].astype(np.float32)
        region *= (1.0 - sub_a)
        region += sub_rgb * sub_a
        frame[y0:y1, x0:x1] = region.astype(np.uint8)

    def apply(self, frame, state):
        """在同一位图上叠加 LOGO、字幕条、时钟。state 为引擎快照子集。"""
        layers_now = state.get("layers") or {}
        logo_slot = bool((layers_now.get("LOGO") or {}).get("on"))

        # 台标：槽位接管后不再重复叠原 LOGO
        if self._logo is not None and state.get("logo_on") and not logo_slot:
            rgb, a, x, y = self._logo
            self.blend(frame, (rgb, a), x, y)

        if state.get("l3_on"):
            layer = self.build_l3(state.get("l3_title", ""), state.get("l3_sub", ""))
            dx = int(state.get("l3_dx", 0))
            op = float(state.get("l3_alpha", 1.0))
            self.blend(frame, layer, 64 + dx, self.h - self.l3_h - 72, op)
            self._l3_top = self.h - self.l3_h - 72
        else:
            self._l3_top = None

        if state.get("sub_on"):
            layer = self.build_subtitle(state.get("sub_text", ""))
            if layer is not None:
                rgb, a = layer
                x = (self.w - a.shape[1]) // 2
                y = self.h - a.shape[0] - 96
                # 人名条开启时字幕上抬，避免两行字压在一起
                if self._l3_top is not None:
                    y = min(y, self._l3_top - a.shape[0] - 14)
                self.blend(frame, layer, x, y)

        if state.get("clock_on"):
            text = state.get("clock_text", "")
            if text:
                self.blend(frame, self.build_clock(text), 40, 40)

        # 9 个可配槽位（左上/右上/左下/右下/中上/中下/全屏1/全屏2/台标）
        for name, spec in (state.get("layers") or {}).items():
            if not spec or not spec.get("on"):
                continue
            dx, dy = int(spec.get("dx", 0)), int(spec.get("dy", 0))
            # 全屏 1/2 与台标：优先叠图片（上传的图 / 片头 / 台标图）
            if name in ("FS1", "FS2", "LOGO") and spec.get("img"):
                is_logo = name == "LOGO"
                fit = "custom" if is_logo else spec.get("fit", "contain")
                layer = self.image_layer(spec["img"], fit, spec.get("size", 60 if is_logo else None))
                if layer is None:
                    continue
                _, a = layer
                if is_logo:
                    # 台标：按 height=size 缩放，摆右上角，配合 dx/dy 微调
                    x, y = self.place("TR", a.shape[1], a.shape[0], dx, dy)
                elif fit == "custom":
                    x, y = self.place(spec.get("anchor", "FS1"), a.shape[1], a.shape[0], dx, dy)
                else:
                    x, y = (self.w - a.shape[1]) // 2 + dx, (self.h - a.shape[0]) // 2 + dy
                self.blend(frame, layer, x, y)
                continue
            if name == "LOGO" and self._logo_img is not None:
                layer = self.logo_layer(int(spec.get("size", 60)))
                if layer is None:
                    continue
                _, a = layer
                x = self.w - a.shape[1] - self.logo_margin + dx
                y = self.logo_margin + dy
                self.blend(frame, layer, x, y)
                continue
            layer = self.build_text_block(
                spec.get("text", ""),
                spec.get("size", 34),
                parse_color(spec.get("color", "#ffffff")),
                spec.get("font", "hei"),
                bool(spec.get("bg", True)),
            )
            if layer is None:
                continue
            _, a = layer
            x, y = self.place(spec.get("anchor", "MC"), a.shape[1], a.shape[0], dx, dy)
            self.blend(frame, layer, x, y)
        return frame