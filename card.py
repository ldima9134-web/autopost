"""Картинка-обкладинка для поста: колір каналу, заголовок, адреса каналу.

Малюємо самі, тому жодних чужих фото і проблем з авторськими правами.
Потрібен Pillow (pip install pillow). Якщо його немає, бот постить без картинок.
"""

from __future__ import annotations

import io
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
FONT_BOLD = os.path.join(HERE, "fonts", "DejaVuSans-Bold.ttf")
FONT_REG = os.path.join(HERE, "fonts", "DejaVuSans.ttf")

# Емодзі та інші символи, яких немає у шрифті, на картинці стали б квадратиками.
_NO_FONT = re.compile("[\U0001F000-\U0001FFFF\u2600-\u27BF\uFE0F\u200D]")


def clean_headline(text: str, limit: int = 110) -> str:
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    first = _NO_FONT.sub("", first)
    first = re.sub(r"[*_#`]", "", first)
    first = re.sub(r"\s+", " ", first).strip(" :-–—")
    if len(first) > limit:
        first = first[:limit].rsplit(" ", 1)[0] + "…"
    return first


def _hex(c: str):
    c = c.lstrip("#")
    return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))


def _wrap(draw, text, font, width):
    words, lines, cur = text.split(), [], ""
    for w in words:
        test = (cur + " " + w).strip()
        if draw.textlength(test, font=font) <= width:
            cur = test
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def render_card(headline: str, channel_name: str, channel_id: str, color: str = "#1F4E79",
                accent: str = "#FFD43B") -> bytes | None:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return None
    W, H, pad = 1280, 720, 80
    bg = _hex(color)
    img = Image.new("RGB", (W, H), bg)
    d = ImageDraw.Draw(img)
    # легкий градієнт донизу
    for y in range(H):
        k = 1 - 0.25 * y / H
        d.line([(0, y), (W, y)], fill=tuple(int(v * k) for v in bg))
    d.rectangle([0, 0, 18, H], fill=_hex(accent))

    small = ImageFont.truetype(FONT_REG, 34)
    d.text((pad, 60), channel_name.upper(), font=small, fill=_hex(accent))

    text = clean_headline(headline) or channel_name
    size = 76
    while size >= 40:
        font = ImageFont.truetype(FONT_BOLD, size)
        lines = _wrap(d, text, font, W - 2 * pad)
        line_h = int(size * 1.22)
        if len(lines) <= 5 and len(lines) * line_h <= H - 300:
            break
        size -= 6
    lines = lines[:5]
    y = (H - len(lines) * line_h) // 2 + 10
    for ln in lines:
        d.text((pad, y), ln, font=font, fill=(255, 255, 255))
        y += line_h

    d.text((pad, H - 90), channel_id, font=small, fill=(220, 228, 240))
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def render_avatar(line1: str, line2: str, color: str, accent: str, size: int = 640) -> bytes:
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGB", (size, size), _hex(color))
    d = ImageDraw.Draw(img)
    r = size // 2 - 20
    d.ellipse([size // 2 - r, size // 2 - r, size // 2 + r, size // 2 + r], outline=_hex(accent), width=14)
    for text, fs, dy, fill in ((line1, 96, -60, (255, 255, 255)), (line2, 74, 60, _hex(accent))):
        f = ImageFont.truetype(FONT_BOLD, fs)
        while d.textlength(text, font=f) > size - 150:
            fs -= 4
            f = ImageFont.truetype(FONT_BOLD, fs)
        w = d.textlength(text, font=f)
        d.text(((size - w) / 2, size / 2 + dy - fs / 2), text, font=f, fill=fill)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()
