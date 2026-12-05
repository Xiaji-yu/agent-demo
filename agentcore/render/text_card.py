"""通用文字卡片渲染：把纯文本 / 歌词 / 长文渲染成项目风格长图（PNG 出）。

与 ``overview.py`` / ``rank.py`` / ``review.py`` 共用 ``style.py`` 的绘制语言：
纸色底、1px 墨线直角面板、45° 斜纹、黑白状态表达（与 ``/agent-web`` CSS 对应）。

    页眉：项目标记 + 名称 / 右侧时间
    标题（可选）
    正文面板：CJK 贪心换行，左侧 3px 墨条
    页脚：来源说明 / 字数或「已截断」

**门禁**（防止一段三万字把 Pillow 拖死——同步渲染无法被超时取消）：

- 输入超过 ``MAX_TEXT_CHARS_SOFT``：按行截断，``truncated=True`` / ``reason="too_long"``
- 画布超过 ``MAX_IMAGE_HEIGHT``：按行截断，``truncated=True`` / ``reason="too_large"``
- 无中文字体 / 空内容 / 绘制异常：``png=None`` + 明确 ``reason``，调用方降级文本

**表格增强**：自动识别 Markdown 表格与「两列以上空格分隔」的纯文本表格，
按固定列宽绘制；其余 Markdown/HTML 仍按纯文本处理。不执行任何内容、不联网。
缺字形的 emoji 由字体渲染成方框（与其它渲染图一致），调用方不要据此判断内容丢失。

纯绘制模块：不 import nonebot、不碰网络。
"""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass

from PIL import Image, ImageDraw

from agentcore import tz
from agentcore.render.branding import draw_brand_label
from agentcore.render.fonts import ensure_font_probed, font_for
from agentcore.render.fonts import font as _font
from agentcore.render.style import INK, INK_SOFT, MUTED, PAPER, hatch
from agentcore.render.table import (
    _SEP_LINE,
    _TABLE_LINE,
    compact_key_value_table,
    render_table_png,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- 门禁
MAX_TEXT_CHARS_SOFT = 6000  # 单张图完整渲染的软上限（约 60–80 行）
MAX_TEXT_CHARS_HARD = 12000  # skill 入口硬上限：超过直接拒绝，提示摘要/分段
MAX_IMAGE_HEIGHT = 4000  # 画布高度上限（手机长图可读范围）
MAX_PIXELS = 8_000_000  # 兜底：900×4000 远低于此，防未来改宽后失控

# ---------------------------------------------------------------- 画布与排版
W = 900
PAD = 32
GAP = 14
HEADER_H = 26
TITLE_SIZE = 30
TITLE_LINE_H = 44
HEADING_SIZE = 24
HEADING_LINE_H = 38
BODY_SIZE = 19
BODY_LINE_H = 32
BODY_PAD_X = 24
BODY_PAD_Y = 22
FOOT_SIZE = 13
FOOT_LINE_H = 18
TABLE_GAP = 10
_MAX_PLAIN_COLS = 8

_CONTROL_RE = re.compile(r"[\x00-\x08\x0e-\x1f\x7f]")
_PLAIN_COLUMNS = re.compile(r" {2,}")
_TABLE_SEPARATOR_CELL = re.compile(r"^:?-{2,}:?$")
_HEADING_RE = re.compile(r"^#{1,6}\s+(.*)$")


@dataclass(frozen=True)
class HeadingBlock:
    text: str


@dataclass(frozen=True)
class TextCardResult:
    """渲染结果：png 为 None 时 reason 说明降级原因。"""

    png: bytes | None
    truncated: bool = False
    reason: str = ""
    chars: int = 0


def render_text_card_png(
    body: str,
    title: str = "",
    footer: str = "",
    *,
    now: float | None = None,
) -> TextCardResult:
    """把 ``body`` 渲染成 PNG 长图；任何失败都返回空 png + reason，不抛异常。"""
    text = _clean(body)
    if not text:
        return TextCardResult(None, reason="empty")

    if not ensure_font_probed():
        return TextCardResult(None, reason="no_font")

    total_chars = len(text)
    truncated = False
    reason = ""
    if total_chars > MAX_TEXT_CHARS_SOFT:
        text = _truncate_chars(text, MAX_TEXT_CHARS_SOFT)
        truncated = True
        reason = "too_long"

    try:
        png, cut_by_height = _render(
            text,
            title.strip(),
            footer.strip(),
            now or tz.now().timestamp(),
            truncated=truncated,
        )
    except Exception:
        logger.warning("text card render failed", exc_info=True)
        return TextCardResult(None, reason="render_error", chars=total_chars)

    if cut_by_height:
        truncated = True
        reason = reason or "too_large"
    return TextCardResult(png, truncated=truncated, reason=reason, chars=total_chars)


def _clean(text: str) -> str:
    """控制字符清洗 + 统一换行；与 engine/fs 的清洗口径一致（保留 \\n）。"""
    t = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    t = _CONTROL_RE.sub("", t).replace("\t", "    ")
    return t.strip()


def _truncate_chars(text: str, limit: int) -> str:
    """按字符截断，尽量落在最近的换行处，避免切半个词。"""
    cut = text[:limit]
    nl = cut.rfind("\n")
    if nl > limit * 0.8:
        cut = cut[:nl]
    return cut.rstrip()


def _wrap(draw: ImageDraw.ImageDraw, text: str, f, max_w: int) -> list[str]:
    """CJK 贪心换行：显式换行保留；无空格长串（URL/英文）按字符切。"""
    lines: list[str] = []
    for raw in text.split("\n"):
        if not raw:
            lines.append("")
            continue
        cur = ""
        for ch in raw:
            if cur and draw.textlength(cur + ch, font=f) > max_w:
                lines.append(cur)
                cur = ch
            else:
                cur += ch
        lines.append(cur)
    return lines or [""]


def _plain_row(line: str) -> list[str] | None:
    """把一行空格分隔表格拆成单元格；普通正文返回 None。"""
    stripped = line.strip()
    if not stripped or stripped.startswith(("·", "•", "- ", "* ")):
        return None
    cells = [c.strip() for c in _PLAIN_COLUMNS.split(stripped)]
    if not 2 <= len(cells) <= _MAX_PLAIN_COLS or any(not c for c in cells):
        return None
    return cells


def _plain_table_at(lines: list[str], start: int) -> tuple[list[list[str]], int] | None:
    """识别连续、列数一致的纯文本表格，返回 ``(行, 结束位置)``。

    模型经常用连续空格画表格，但文字卡片若按正文逐字换行，列会被折行彻底打散。
    这里只认至少两行且列数一致的块；纯散文即使出现双空格也不会误判。
    """
    first = _plain_row(lines[start])
    if first is None:
        return None
    rows = [first]
    end = start + 1
    while end < len(lines) and lines[end].strip():
        cells = _plain_row(lines[end])
        if cells is None:
            break
        if len(cells) != len(first):
            # 常见表头省略了最左侧的行名列：「7级  专三  差值」下面是
            # 「攻击力加成  +70%  +100%  +30个百分点」。补一个空表头单元格，
            # 否则表头会被当成正文孤零零留在表格上方。
            if end == start + 1 and len(cells) == len(first) + 1:
                first.insert(0, "")
            else:
                break
        rows.append(cells)
        end += 1
    if len(rows) < 2:
        return None
    rows = [
        row
        for row in rows
        if not all(_TABLE_SEPARATOR_CELL.fullmatch(cell) for cell in row)
    ]
    if len(rows) < 2 or any("|" in cell for row in rows for cell in row):
        return None
    has_number = any(any(ch.isdigit() for ch in cell) for row in rows for cell in row)
    if not has_number and len(rows) < 3:
        return None
    return rows, end


def _pipe_cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _markdown_table_at(lines: list[str], start: int) -> tuple[list[str], int] | None:
    """识别 MD 表格块；模型漏写分隔行时自动补齐，避免伪表格退回正文。"""
    if not _TABLE_LINE.match(lines[start]):
        return None
    end = start
    while end < len(lines) and _TABLE_LINE.match(lines[end]):
        end += 1
    block = lines[start:end]
    if len(block) < 2:
        return None
    if _SEP_LINE.match(block[1]):
        return block, end

    # 只接受列数一致的多行管道表格；单行或列数漂移的正文仍按普通文本处理。
    width = len(_pipe_cells(block[0]))
    if width < 2 or any(len(_pipe_cells(line)) != width for line in block):
        return None
    separator = "| " + " | ".join("---" for _ in range(width)) + " |"
    return [block[0], separator, *block[1:]], end


def _table_image(markdown: str, max_w: int, max_h: int) -> Image.Image | None:
    """复用表格渲染器的列宽/护栏，再缩到正文面板宽度。"""
    png = render_table_png(
        compact_key_value_table(markdown, max_w),
        show_brand=False,
        embedded=True,
    )
    if png is None:
        return None
    with Image.open(io.BytesIO(png)) as source:
        img = source.convert("RGB")
    if img.width > max_w:
        height = max(1, round(img.height * max_w / img.width))
        img = img.resize((max_w, height), Image.Resampling.LANCZOS)
    if img.height > max_h:
        return None
    return img


def _body_blocks(
    text: str, f_body, max_w: int, max_table_h: int
) -> list[list[str] | Image.Image | HeadingBlock]:
    """正文分块：标题、段落与内嵌表格分别排成统一卡片块。"""
    lines = text.split("\n")
    blocks: list[list[str] | Image.Image | HeadingBlock] = []
    prose: list[str] = []

    def flush_prose() -> None:
        if prose:
            blocks.append(
                _wrap(
                    ImageDraw.Draw(Image.new("RGB", (8, 8))),
                    "\n".join(prose),
                    f_body,
                    max_w,
                )
            )
            prose.clear()

    i = 0
    while i < len(lines):
        heading = _HEADING_RE.match(lines[i].strip())
        if heading:
            while prose and not prose[-1].strip():
                prose.pop()
            flush_prose()
            blocks.append(HeadingBlock(heading.group(1).strip()))
            i += 1
            while i < len(lines) and not lines[i].strip():
                i += 1
            continue
        markdown = _markdown_table_at(lines, i)
        plain = _plain_table_at(lines, i) if markdown is None else None
        if markdown is None and plain is None:
            prose.append(lines[i])
            i += 1
            continue
        flush_prose()
        if markdown is not None:
            rows, end = markdown
            table_md = "\n".join(rows)
        else:
            assert plain is not None
            rows, end = plain
            table_md = (
                "\n".join("| " + " | ".join(row) + " |" for row in rows)
                + "\n| "
                + " | ".join("---" for _ in rows[0])
                + " |"
            )
        img = _table_image(table_md, max_w, max_table_h)
        if img is None:
            prose.extend(lines[i:end])
        else:
            blocks.append(img)
            if end < len(lines) and lines[end].strip():
                prose.append("")
        i = end
    flush_prose()
    return blocks


def _fit(draw: ImageDraw.ImageDraw, text: str, f, max_w: int) -> str:
    if draw.textlength(text, font=f) <= max_w:
        return text
    cur = text
    while cur and draw.textlength(cur + "…", font=f) > max_w:
        cur = cur[:-1]
    return (cur + "…") if cur else ""


def _clock(ts: float) -> str:
    return tz.fmt_ts(ts, "%Y-%m-%d %H:%M")


def _footer_note(truncated: bool, cut_by_height: bool, chars: int) -> str:
    """页脚右侧标注：任一维度截断都显示「已截断」（M17）。

    旧条件只看 cut_by_height——软上限截断（半角输入下不触发高度门禁，
    7000 半角字截到 6000 后仅 82 行 < 119 行上限）时页脚显示截断后的
    「6000 字」、图内无任何提示，与「超出截断并在图内标注」的声称不符。
    """
    return "已截断" if (truncated or cut_by_height) else f"{chars} 字"


def _render(
    text: str, title: str, footer: str, now: float, *, truncated: bool = False
) -> tuple[bytes, bool]:
    f_body = _font(BODY_SIZE)
    probe = ImageDraw.Draw(Image.new("RGB", (8, 8)))
    body_w = W - 2 * PAD - 2 * BODY_PAD_X

    has_title = bool(title)
    title_h = (TITLE_LINE_H + GAP + 6) if has_title else 0
    fixed = PAD + HEADER_H + GAP + title_h + BODY_PAD_Y * 2 + GAP + FOOT_LINE_H + PAD
    body_budget = MAX_IMAGE_HEIGHT - fixed
    blocks = _body_blocks(text, f_body, body_w, body_budget - 2 * TABLE_GAP)

    kept: list[list[str] | Image.Image | HeadingBlock] = []
    content_h = 0
    cut_by_height = False
    for block in blocks:
        if isinstance(block, HeadingBlock):
            if content_h + HEADING_LINE_H <= body_budget:
                kept.append(block)
                content_h += HEADING_LINE_H
                continue
            cut_by_height = True
            break
        if isinstance(block, list):
            block_h = len(block) * BODY_LINE_H
            if content_h + block_h <= body_budget:
                kept.append(block)
                content_h += block_h
                continue
            available = max(0, (body_budget - content_h) // BODY_LINE_H)
            if available:
                kept.append(block[:available])
                content_h += available * BODY_LINE_H
            cut_by_height = True
            break
        block_h = block.height + 2 * TABLE_GAP
        if content_h + block_h <= body_budget:
            kept.append(block)
            content_h += block_h
            continue
        # 表格不裁切：放不下就整块省略并标注，避免半张表误导读者。
        cut_by_height = True
        break

    body_h = BODY_PAD_Y * 2 + content_h
    # 高度由截断后的内容决定；budget 已保证不越界，这里再抛是防截断逻辑被改坏
    height = fixed + content_h
    if height > MAX_IMAGE_HEIGHT:
        raise ValueError("text card height exceeds MAX_IMAGE_HEIGHT")
    if W * height > MAX_PIXELS:  # pragma: no cover - 当前常量下不可达
        raise ValueError("text card exceeds MAX_PIXELS")

    img = Image.new("RGB", (W, height), PAPER)
    draw = ImageDraw.Draw(img)

    # 页眉：与其它机器人图片共用固定身份品牌行（不跟随人格）
    draw_brand_label(
        draw,
        PAD,
        PAD,
        max_width=W - 2 * PAD - 120,
        size=14,
    )
    draw.text(
        (W - PAD, PAD + 1),
        _clock(now),
        font=_font(12),
        fill=MUTED,
        anchor="ra",
    )
    hatch_y = PAD + HEADER_H + (GAP - 6) // 2
    hatch(img, (PAD, hatch_y, W - PAD, hatch_y + 6), step=5)

    y = PAD + HEADER_H + GAP
    if has_title:
        y += 6  # 标题与页眉斜纹条留出呼吸间距
        f_title = font_for(title, TITLE_SIZE, bold=True)
        draw.text(
            (PAD, y),
            _fit(probe, title, f_title, W - 2 * PAD),
            font=f_title,
            fill=INK,
            anchor="la",
        )
        y += TITLE_LINE_H + GAP

    draw.rectangle((PAD, y, W - PAD, y + body_h), fill=PAPER, outline=INK, width=1)
    draw.rectangle((PAD, y, PAD + 3, y + body_h), fill=INK)
    cy = y + BODY_PAD_Y - 2
    for block in kept:
        if isinstance(block, HeadingBlock):
            f_heading = font_for(block.text, HEADING_SIZE, bold=True)
            draw.text(
                (PAD + BODY_PAD_X, cy),
                _fit(probe, block.text, f_heading, body_w),
                font=f_heading,
                fill=INK,
                anchor="la",
            )
            cy += HEADING_LINE_H
        elif isinstance(block, list):
            for line in block:
                draw.text(
                    (PAD + BODY_PAD_X, cy),
                    line,
                    font=font_for(line, BODY_SIZE),  # 正文是 LLM/用户文本，按行回落
                    fill=INK_SOFT,
                    anchor="la",
                )
                cy += BODY_LINE_H
        else:
            img.paste(block, (PAD + BODY_PAD_X, cy + TABLE_GAP))
            cy += block.height + 2 * TABLE_GAP
    y += body_h + GAP

    f_foot = _font(FOOT_SIZE)
    left = footer or "YunBot · text card"
    f_left = font_for(left, FOOT_SIZE)
    draw.text(
        (PAD, y),
        _fit(probe, left, f_left, W - 2 * PAD - 120),
        font=f_left,
        fill=MUTED,
        anchor="la",
    )
    right = _footer_note(truncated, cut_by_height, len(text))
    draw.text((W - PAD, y), right, font=f_foot, fill=MUTED, anchor="ra")

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue(), cut_by_height
