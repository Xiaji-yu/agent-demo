"""机器人固定展示身份：环境读取、清洗、长度上限与出站委托。"""

from __future__ import annotations

import pytest

from agentcore import identity


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "助手"),
        ("", "助手"),
        (" \n\t ", "助手"),
        ("  小助手  ", "小助手"),
        ("a\x00b\nc\td\x7f\x85", "abcd"),
        ("\x00\n\x7f", "助手"),
        ("名" * 40, "名" * 32),
    ],
)
def test_bot_display_name_cleans_and_limits(monkeypatch, raw, expected):
    real_getenv = identity.os.getenv

    def fake_getenv(key, default=None):
        if key == "AGENT_BOT_NICKNAME":
            return raw if raw is not None else default
        return real_getenv(key, default)

    # NUL 不能放进真实进程环境，直接钉住读取边界以覆盖控制字符清洗。
    monkeypatch.setattr(identity.os, "getenv", fake_getenv)
    assert identity.bot_display_name() == expected


def test_outbound_bot_nickname_delegates_to_identity(monkeypatch):
    from plugins.qq_agent_adapter import outbound

    monkeypatch.setattr(identity, "bot_display_name", lambda: "共享身份")
    assert outbound.bot_nickname() == "共享身份"
