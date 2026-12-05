"""机器人展示身份：与人格、聊天上下文无关的固定显示名。"""

from __future__ import annotations

import os
import unicodedata

DEFAULT_BOT_NAME = "助手"
MAX_BOT_NAME_CHARS = 32


def bot_display_name() -> str:
    """读取 ``AGENT_BOT_NICKNAME``，清洗并限制为适合图片/转发卡片的名字。"""
    raw = os.getenv("AGENT_BOT_NICKNAME") or ""
    name = "".join(ch for ch in raw if unicodedata.category(ch) != "Cc").strip()
    name = name[:MAX_BOT_NAME_CHARS].strip()
    return name or DEFAULT_BOT_NAME
