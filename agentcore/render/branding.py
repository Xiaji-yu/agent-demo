"""机器人图片的共享品牌栏：固定显示名、动态字体回落与像素级截断。"""

from __future__ import annotations

from PIL import Image, ImageDraw

from agentcore.identity import bot_display_name
from agentcore.render.fonts import font_for
from agentcore.render.style import INK, LINE_SOFT, MUTED, PAPER

BRAND_HEIGHT = 40
BRAND_NAME_SIZE = 18
_LABEL_GAP = 12


def _fit(draw: ImageDraw.ImageDraw, text: str, font, max_w: int) -> str:
    """把品牌文字截到 max_w 像素内，避免窄表格或超长名字溢出。"""
    if max_w <= 0:
        return ""
    if draw.textlength(text, font=font) <= max_w:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if draw.textlength(text[:mid] + "…", font=font) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    if not lo:
        return "…" if draw.textlength("…", font=font) <= max_w else ""
    return text[:lo] + "…"


def draw_brand_label(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    *,
    max_width: int,
    size: int = 14,
    color: tuple[int, int, int] = INK,
    marker: str = "square",
    suffix: str = "",
) -> None:
    """在指定位置画品牌标记与名字；名字始终来自机器人身份而非人格。"""
    if max_width <= 0:
        return
    label = bot_display_name() + suffix
    font = font_for(label, size, bold=True)
    fitted = _fit(draw, label, font, max_width - _LABEL_GAP)
    if marker == "diamond":
        d = 4
        cx, cy = x + d, y + 12
        draw.polygon(
            [(cx, cy - d), (cx + d, cy), (cx, cy + d), (cx - d, cy)], fill=color
        )
    else:
        draw.rectangle((x, y + 8, x + 4, y + 12), fill=color)
    draw.text((x + _LABEL_GAP, y), fitted, font=font, fill=color, anchor="la")


def draw_brand_bar(
    draw: ImageDraw.ImageDraw,
    width: int,
    *,
    pad: int = 32,
    right_text: str = "",
) -> int:
    """画顶部约 40px 品牌栏，返回品牌栏底边坐标。"""
    right_font = font_for(right_text, 13) if right_text else None
    right_w = int(draw.textlength(right_text, font=right_font)) if right_text else 0
    name_width = max(0, width - 2 * pad - right_w - (24 if right_text else 0))
    draw_brand_label(
        draw,
        pad,
        9,
        max_width=name_width,
        size=BRAND_NAME_SIZE,
    )
    if right_text and right_font is not None:
        draw.text(
            (width - pad, 11),
            right_text,
            font=right_font,
            fill=MUTED,
            anchor="ra",
        )
    draw.line((pad, BRAND_HEIGHT - 1, width - pad, BRAND_HEIGHT - 1), fill=LINE_SOFT)
    return BRAND_HEIGHT


def add_brand_bar(
    img: Image.Image, *, pad: int = 32, right_text: str = ""
) -> Image.Image:
    """在已有图片上方增加共享品牌栏，原图内容整体下移。"""
    out = Image.new("RGB", (img.width, img.height + BRAND_HEIGHT), PAPER)
    out.paste(img, (0, BRAND_HEIGHT))
    draw_brand_bar(ImageDraw.Draw(out), out.width, pad=pad, right_text=right_text)
    return out
