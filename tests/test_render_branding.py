"""机器人渲染图片品牌栏：固定名字、动态字体、像素截断与内嵌表格去重。"""

from __future__ import annotations

import inspect
import io

import pytest
from PIL import Image, ImageDraw

from agentcore import identity
from agentcore.render import (
    branding,
    cloud,
    fonts,
    overview,
    rank,
    review,
    table,
    text_card,
)
from plugins.qq_agent_adapter import help_render

pytestmark = pytest.mark.skipif(
    not fonts.ensure_font_probed(), reason="环境无 CJK 字体，跳过渲染测试"
)

TABLE = "| 项目 | 数值 |\n|---|---|\n| 攻击 | 100 |"


def _open(png: bytes) -> Image.Image:
    return Image.open(io.BytesIO(png))


def _rank_png() -> bytes:
    return rank.render_rank_png("周榜", [rank.RankRow(1, "甲", 10, 100.0)], total=10)


def _cloud_png() -> bytes:
    return cloud.render_cloud_png("词云", [("服务器", 10), ("机器人", 8)])


def _review_png() -> bytes:
    return review.render_review_png("周报", {"msgs": 10})


def _overview_png() -> bytes:
    return overview.render_overview_png({"overview": {}}, now=1790026700.0)


def _table_png() -> bytes:
    return table.render_table_png(TABLE)


def _text_png() -> bytes:
    return text_card.render_text_card_png("正文", now=1790026700.0).png


def _help_png() -> bytes:
    return help_render.render_help_image()


def test_identity_and_branding_stay_platform_independent():
    for module in (identity, branding):
        assert "nonebot" not in inspect.getsource(module)


def test_brand_label_uses_font_for_and_pixel_truncation(monkeypatch):
    name = "名" * identity.MAX_BOT_NAME_CHARS
    monkeypatch.setenv("AGENT_BOT_NICKNAME", name)
    font_calls: list[tuple[str, int, bool]] = []
    drawn: list[str] = []
    real_font_for = branding.font_for
    real_text = ImageDraw.ImageDraw.text

    def spy_font_for(text, size, bold=False):
        font_calls.append((text, size, bold))
        return real_font_for(text, size, bold=bold)

    def spy_text(self, xy, text, *args, **kwargs):
        drawn.append(str(text))
        return real_text(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(branding, "font_for", spy_font_for)
    monkeypatch.setattr(ImageDraw.ImageDraw, "text", spy_text)
    img = Image.new("RGB", (200, 40), branding.PAPER)
    draw = ImageDraw.Draw(img)
    branding.draw_brand_label(draw, 10, 5, max_width=70, size=18)

    assert font_calls and font_calls[0][0] == name
    assert len(drawn) == 1
    assert drawn[0].endswith("…")
    font = real_font_for(name, 18, bold=True)
    assert draw.textlength(drawn[0], font=font) <= 70 - branding._LABEL_GAP


def test_add_brand_bar_reserves_height_and_shifts_original_pixels():
    source = Image.new("RGB", (100, 50), (255, 0, 0))
    branded = branding.add_brand_bar(source, pad=12)
    assert branded.size == (100, 50 + branding.BRAND_HEIGHT)
    assert branded.getpixel((0, 0)) == branding.PAPER
    assert branded.getpixel((0, branding.BRAND_HEIGHT)) == (255, 0, 0)


@pytest.mark.parametrize(
    "render",
    [
        _rank_png,
        _cloud_png,
        _review_png,
        _overview_png,
        _table_png,
        _text_png,
        _help_png,
    ],
    ids=["rank", "cloud", "review", "overview", "table", "text_card", "help"],
)
def test_every_renderer_uses_configured_bot_name(monkeypatch, render):
    monkeypatch.setenv("AGENT_HELP_IMAGE", "1")
    monkeypatch.setenv("AGENT_BOT_NICKNAME", "品牌甲")
    first = render()
    monkeypatch.setenv("AGENT_BOT_NICKNAME", "品牌乙")
    second = render()
    assert first is not None and second is not None
    assert first != second, "渲染结果没有随 AGENT_BOT_NICKNAME 改变（品牌缺失或写死）"


def test_rank_adds_brand_height_without_changing_row_geometry():
    png = _rank_png()
    expected = (
        rank.PAD
        + rank.TITLE_LINE_H
        + rank.GAP
        + rank.ROW_H
        + rank.GAP
        + rank.FOOT_H
        + rank.PAD
        + branding.BRAND_HEIGHT
    )
    assert _open(png).height == expected


def test_cloud_keeps_words_out_of_brand_bar():
    png = _cloud_png()
    assert _open(png).size == (cloud.W, cloud.CONTENT_H + branding.BRAND_HEIGHT)
    boxes = []
    for idx, (word, count) in enumerate([("服务器", 10), ("机器人", 8)]):
        layer, w, h = cloud._text_layer(word, cloud._font_size(count, 10), 0)
        pos = cloud._place(boxes, w, h, idx)
        assert pos is not None
        x, y = pos
        assert y >= branding.BRAND_HEIGHT
        boxes.append((x, y, x + w, y + h))


def test_review_adds_brand_height_without_changing_fact_panel_geometry():
    expected = (
        review.PAD
        + review.TITLE_LINE_H
        + review.GAP
        + review.FACT_PAD * 2
        + review.FACT_ROW_H * 3
        + review.PAD
        + branding.BRAND_HEIGHT
    )
    assert _open(_review_png()).height == expected


def test_overview_geometry_starts_below_brand_bar():
    assert overview.metrics_top() == (
        branding.BRAND_HEIGHT
        + overview.PAD
        + overview.HOST_LINE_H
        + overview.LIVE_LINE_H
        + overview.HEADER_GAP
    )
    assert overview.render_height({}) >= overview.metrics_top()


def test_standalone_table_brand_can_be_suppressed_for_embedding():
    branded = _open(_table_png())
    plain = _open(table.render_table_png(TABLE, show_brand=False))
    assert branded.size == (plain.width, plain.height + branding.BRAND_HEIGHT)


def test_text_card_embedded_table_suppresses_inner_brand(monkeypatch):
    seen: list[dict] = []
    real_render = text_card.render_table_png

    def spy(*args, **kwargs):
        seen.append(kwargs)
        return real_render(*args, **kwargs)

    monkeypatch.setattr(text_card, "render_table_png", spy)
    assert text_card._table_image(TABLE, 500, 500) is not None
    assert seen == [{"show_brand": False, "embedded": True}]
