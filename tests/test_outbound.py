"""出站投递：阈值分层 / 合并转发降级 / 节流。

时钟与 sleep 全部注入，测试不真的等待。

约定：
- 凡是「不该发文件」的用例，都要把文件发送 stub 成**成功**再断言未被调用——
  否则真实实现在测试环境必然失败，用例会因为环境巧合而通过（假阳性）。
"""

import asyncio
import logging

import pytest

from plugins.qq_agent_adapter import outbound
from plugins.qq_agent_adapter.outbound import (
    MODE_CHUNKED,
    MODE_FILE,
    MODE_FORWARD,
    MODE_SINGLE,
    MODE_TABLE_IMAGE,
    MODE_UNCONFIRMED,
    OutboundThrottle,
    deliver_reply,
    forward_max,
    max_nodes,
    merge_segments,
    single_max,
    split_message,
)


class FakeTime:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds


class FakeBot:
    self_id = "10001"

    def __init__(
        self,
        fail_apis: dict[str, Exception] | None = None,
        fail_group_upload: bool = False,
        group_upload_error: Exception | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.delivered: list[tuple[str, object]] = []
        self.fail_apis = fail_apis or {}
        self.fail_group_upload = fail_group_upload
        self.group_upload_error = group_upload_error
        self.group_files: list[tuple] = []
        self.fail_send_at: int | None = None
        self._send_count = 0

    async def send_group_msg(self, **kwargs):
        self._send_count += 1
        if self.fail_send_at is not None and self._send_count == self.fail_send_at:
            raise RuntimeError(f"send failed at chunk {self._send_count}")
        self.calls.append(("send_group_msg", kwargs))
        self.delivered.append(("text", kwargs["message"]))

    async def send_private_msg(self, **kwargs):
        self._send_count += 1
        if self.fail_send_at is not None and self._send_count == self.fail_send_at:
            raise RuntimeError(f"send failed at chunk {self._send_count}")
        self.calls.append(("send_private_msg", kwargs))
        self.delivered.append(("text", kwargs["message"]))

    async def call_api(self, api: str, **kwargs):
        if api in self.fail_apis:
            raise self.fail_apis[api]
        self.calls.append((api, kwargs))
        self.delivered.append((api, kwargs.get("messages")))
        return {"status": "ok"}

    async def upload_group_file(self, **kwargs):
        if self.group_upload_error is not None:
            raise self.group_upload_error
        if self.fail_group_upload:
            raise RuntimeError("group upload failed")
        self.calls.append(("upload_group_file", kwargs))
        self.group_files.append(
            (kwargs.get("group_id"), kwargs.get("file"), kwargs.get("name"))
        )
        return {"status": "ok"}

    def apis(self) -> list[str]:
        return [name for name, _ in self.calls]


@pytest.fixture(autouse=True)
def _isolate_outbound_env(monkeypatch):
    """隔离开发机 .env（L24，REVIEW-6ec3f7c..a36ea1d）。

    ``tests/conftest.py`` 的 ``load_dotenv`` 会把本机 ``.env`` 泄漏进测试会话。
    ``b885f26`` 已为 ``AGENT_REPLY_SINGLE_MAX`` 单独 pin 过一次，但同文件的
    ``AGENT_TABLE_TO_IMAGE`` 没跟上——实测 ``AGENT_TABLE_TO_IMAGE=0`` 时本文件
    **4 failed**（TestTableToImage 三条 + test_render_does_not_block_event_loop）。

    这里统一回到"未设置 → 回落默认 True"的语义；需要关闭表格转图的用例自行
    setenv（如 test_...）。
    """
    for key in (
        "AGENT_TABLE_TO_IMAGE",
        "AGENT_REPLY_SINGLE_MAX",
        "AGENT_REPLY_MERGE_SEGMENTS",
        "AGENT_REPLY_FORWARD",
        "AGENT_REPLY_FORWARD_MAX",
        "AGENT_REPLY_FORWARD_MAX_NODES",
        "AGENT_REPLY_FILE_IN_GROUP",
        "AGENT_OUTBOUND_MIN_INTERVAL",
        "AGENT_OUTBOUND_GLOBAL_MIN_INTERVAL",
        "AGENT_OUTBOUND_PER_MIN",
        "AGENT_OUTBOUND_MAX_WAIT",
        "AGENT_OUTBOUND_MAX_TARGETS",
    ):
        monkeypatch.delenv(key, raising=False)


def no_wait_throttle() -> OutboundThrottle:
    """路由用：不引入任何等待。"""
    return OutboundThrottle(min_interval=0.0, global_min_interval=0.0, per_window=0)


def long_text(chars: int) -> str:
    """构造长度确定、每段内容**可区分**的多块文本。

    分段必须可区分：否则「倒序发送」「重复发送同一块」这类变异检测不到。
    """
    parts: list[str] = []
    total = 0
    i = 0
    while total < chars:
        unit = f"第{i:03d}段内容需要足够长才能切分。"
        parts.append(unit)
        total += len(unit)
        i += 1
    return "".join(parts)


def stub_file_send(
    monkeypatch, calls: list | None = None, *, ok: bool = True, raises=None
):
    """把文件发送替换成可控实现，返回记录用的 list。"""
    sent: list = calls if calls is not None else []

    async def fake(user_id, content, filename="report.md", *, bot=None):
        sent.append(
            {"user_id": user_id, "len": len(content), "filename": filename, "bot": bot}
        )
        if raises is not None:
            raise raises
        return "FILE_OK: 已发送" if ok else "[文件发送失败，返回文本内容]..."

    monkeypatch.setattr("agentcore.skills.file_sender.send_markdown_file", fake)
    return sent


def nodes_of(bot: FakeBot) -> list:
    for name, kwargs in bot.calls:
        if name.endswith("forward_msg"):
            return kwargs["messages"]
    return []


# ---------------------------------------------------------------------------
# 阈值与切分
# ---------------------------------------------------------------------------
class TestThresholds:
    def test_defaults(self, monkeypatch):
        for key in (
            "AGENT_REPLY_SINGLE_MAX",
            "AGENT_REPLY_FORWARD_MAX",
            "AGENT_REPLY_FORWARD_MAX_NODES",
            "AGENT_REPLY_MERGE_SEGMENTS",
            "AGENT_REPLY_FORWARD",
        ):
            monkeypatch.delenv(key, raising=False)
        # 新分层：每段 100 字；>1500 字直接发文件；>3 段才合并转发
        assert single_max() == 100
        assert forward_max() == 1500
        assert merge_segments() == 3
        assert max_nodes() >= 15  # 100 字/段时 1500 字约 15 段，节点上限必须跟得上

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "800")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "2000")
        monkeypatch.setenv("AGENT_REPLY_MERGE_SEGMENTS", "5")
        assert single_max() == 800
        assert forward_max() == 2000
        assert merge_segments() == 5

    def test_invalid_value_falls_back(self, monkeypatch):
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "abc")
        assert single_max() == 100
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "10")  # 低于下限
        assert single_max() == 100
        monkeypatch.setenv("AGENT_REPLY_MERGE_SEGMENTS", "0")  # 低于下限
        assert merge_segments() == 3

    def test_forward_max_never_below_single_max(self, monkeypatch):
        # 配成反向（发文件阈值 < 单条阈值）时不能自相矛盾，恰好抬到单条阈值
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "3000")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "1000")
        assert forward_max() == 3000


class TestSplitMessage:
    def test_basics(self):
        assert split_message("") == []
        assert split_message("hello") == ["hello"]
        assert len(split_message("第一句。第二句。第三句。", 10)) > 1

    def test_skips_whitespace_only_chunks(self):
        chunks = split_message("w" + " " * 500 + "w", 100)
        assert chunks
        assert all(c.strip() for c in chunks)

    def test_keeps_newlines_in_chunk(self):
        text = "第一行\n第二行\n第三行"
        assert split_message(text, 50) == [text]

    def test_cuts_at_punct_not_mid_word(self):
        seg = "**年柱**：辛巳（白蜡金），**月柱**：丙申（山下火）。" * 8
        chunks = split_message(seg, max_len=40)
        assert len(chunks) > 1
        assert "".join(chunks).replace(" ", "") == seg.replace(" ", "")
        for c in chunks[:-1]:
            assert c[-1] in "。，；、！？：\n" or c.endswith("）")

    def test_preserves_code_indent_and_blank_lines(self):
        """评审发现：逐行 strip 会把长回复里的代码块压平（缩进与空行全丢）。

        2026-11-17 起空行 = 消息边界（围栏外），块**之间**的空行不再保留在正文里；
        围栏**内部**的空行与缩进必须原样保留（代码块不许被压平，也不许被空行
        边界拦腰切开）。
        """
        code = (
            "下面是一段修复建议。\n\n```python\ndef f(x):\n\n    if x:\n"
            "        return 1\n    return 0\n```\n\n"
        )
        text = code * 60
        chunks = split_message(text, 1500)
        assert len(chunks) > 1
        joined = "".join(chunks)
        assert "\n    if x:" in joined or joined.count("    if x:") > 0
        assert "        return 1" in joined
        # 围栏内空行保留：def f(x): 与 if x: 之间的空行还在同一段里
        assert "def f(x):\n\n    if x:" in joined

    def test_blank_lines_split_semantic_segments(self):
        """空行 = 语义边界：多条短消息各自独立成条，不跨段拼装（2026-11-17）。

        变异哨兵：删掉空行预切分（或把短路 `len(paras) <= 1` 改回 `True`），
        本用例必须红——两段 40 字会被拼成一条 82 字的大块。
        """
        text = "A" * 40 + "\n\n" + "B" * 40
        assert split_message(text, 100) == ["A" * 40, "B" * 40]
        # 总长 ≤ max_len 也照样拆：短路的「单条快速路径」不适用于含边界的文本
        assert split_message("短一。\n\n短二。", 100) == ["短一。", "短二。"]
        # 单换行不是边界（代码行、地址列表这类软换行留在同一条里）
        assert split_message("第一行\n第二行\n第三行", 100) == [
            "第一行\n第二行\n第三行"
        ]

    def test_code_fence_blank_line_not_a_boundary(self):
        """围栏内的空行不是消息边界——代码块不能被拦腰切成两条消息。"""
        text = "看这段。\n\n```python\na = 1\n\nb = 2\n```\n\n说完了。"
        chunks = split_message(text, 100)
        assert chunks == ["看这段。", "```python\na = 1\n\nb = 2\n```", "说完了。"]

    def test_no_non_whitespace_loss(self):
        text = ("甲。" * 700) + "\n" + ("乙" * 900)
        chunks = split_message(text, 400)
        # 分块首尾空白会被裁掉，非空白字符必须一个不少、顺序不变
        assert "".join(chunks).replace("\n", "").replace(" ", "") == text.replace(
            "\n", ""
        ).replace(" ", "")


# ---------------------------------------------------------------------------
# 分层投递
# ---------------------------------------------------------------------------
class TestDeliverReplyRouting:
    @pytest.mark.asyncio
    async def test_short_group_reply_is_single_message(self):
        bot = FakeBot()
        mode = await deliver_reply(
            bot, kind="group", ident=1, text="短回复", throttle=no_wait_throttle()
        )
        assert mode == MODE_SINGLE
        assert bot.apis() == ["send_group_msg"]
        assert bot.calls[0][1]["group_id"] == 1

    @pytest.mark.asyncio
    async def test_short_private_reply_uses_private_api(self):
        """私聊单条分支此前零覆盖：把它误改成群发也不会被发现。"""
        bot = FakeBot()
        mode = await deliver_reply(
            bot, kind="private", ident=9, text="短回复", throttle=no_wait_throttle()
        )
        assert mode == MODE_SINGLE
        assert bot.apis() == ["send_private_msg"]
        assert bot.calls[0][1]["user_id"] == 9

    @pytest.mark.asyncio
    async def test_medium_reply_uses_forward(self, monkeypatch):
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "5000")
        bot = FakeBot()
        text = long_text(400)
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=77,
            text=text,
            self_id="10001",
            nickname="助手",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_FORWARD
        assert bot.apis() == ["send_group_forward_msg"]
        assert bot.calls[0][1]["group_id"] == 77

        nodes = nodes_of(bot)
        assert len(nodes) > 1
        assert all(node.type == "node" for node in nodes)
        assert all(node.data["user_id"] == "10001" for node in nodes)
        assert all(node.data["nickname"] == "助手" for node in nodes)
        # 内容必须完整：否则「把整条回复发成空消息」这种 bug 没人能发现
        assert "".join(n.data["content"] for n in nodes).replace(
            "\n", ""
        ) == text.replace("\n", "")

    @pytest.mark.asyncio
    async def test_forward_nickname_param_is_honored(self, monkeypatch):
        """昵称必须真的用调用方给的值（原用例只断言默认值"助手"，把参数改成忽略默认值
        也照样通过 → 覆盖不到参数传递）。"""
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_BOT_NICKNAME", "环境昵称")
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=77,
            text=long_text(400),
            self_id="10001",
            throttle=no_wait_throttle(),
            nickname="显式昵称",
        )
        assert mode == outbound.MODE_FORWARD
        nicknames = {node.data["nickname"] for node in nodes_of(bot)}
        assert nicknames == {"显式昵称"}, nicknames

    @pytest.mark.asyncio
    async def test_forward_nickname_falls_back_to_env(self, monkeypatch):
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_BOT_NICKNAME", "环境昵称")
        bot = FakeBot()
        await deliver_reply(
            bot,
            kind="group",
            ident=77,
            text=long_text(400),
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        nodes = nodes_of(bot)
        assert {node.data["nickname"] for node in nodes} == {"环境昵称"}
        assert "".join(n.data["content"] for n in nodes).replace("\n", "") == long_text(
            400
        ).replace("\n", "")

    @pytest.mark.asyncio
    async def test_private_uses_private_forward_api(self, monkeypatch):
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="private",
            ident=555,
            text=long_text(400),
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_FORWARD
        assert bot.apis() == ["send_private_forward_msg"]
        assert bot.calls[0][1]["user_id"] == 555

    @pytest.mark.asyncio
    async def test_compat_fallback_api_is_used_and_correctly_shaped(self, monkeypatch):
        """第一个 API 不被支持时，第二跳要真的发出去，且请求体正确。"""
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        bot = FakeBot(
            fail_apis={"send_group_forward_msg": RuntimeError("unsupported action")}
        )
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=42,
            text=long_text(400),
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_FORWARD
        assert bot.apis() == ["send_forward_msg"]
        kwargs = bot.calls[0][1]
        assert kwargs["message_type"] == "group"
        assert kwargs["group_id"] == 42
        assert len(kwargs["messages"]) > 1

    @pytest.mark.asyncio
    async def test_compat_fallback_private_shape(self, monkeypatch):
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        bot = FakeBot(
            fail_apis={"send_private_forward_msg": RuntimeError("unsupported action")}
        )
        mode = await deliver_reply(
            bot,
            kind="private",
            ident=7,
            text=long_text(400),
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_FORWARD
        kwargs = bot.calls[0][1]
        assert kwargs["message_type"] == "private"
        assert kwargs["user_id"] == 7


class TestDeliverReplyFallback:
    @pytest.mark.asyncio
    async def test_forward_failure_falls_back_to_chunked(self, monkeypatch):
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        bot = FakeBot(
            fail_apis={
                "send_group_forward_msg": RuntimeError("nope"),
                "send_forward_msg": RuntimeError("nope"),
            }
        )
        text = long_text(400)
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=1,
            text=text,
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_CHUNKED
        sent = [kw["message"] for name, kw in bot.calls if name == "send_group_msg"]
        assert len(sent) == len(split_message(text, 100))  # 精确条数，不用自证式断言
        assert "".join(sent).replace("\n", "") == text.replace("\n", "")

    @pytest.mark.asyncio
    async def test_uncertain_timeout_does_not_resend(self, monkeypatch):
        """超时可能「已送达但响应丢了」：此时重发就是重复刷屏。"""
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        bot = FakeBot(
            fail_apis={
                "send_group_forward_msg": TimeoutError("ws timeout after send"),
                "send_forward_msg": TimeoutError("ws timeout after send"),
            }
        )
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=1,
            text=long_text(400),
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_UNCONFIRMED
        # 只尝试过一次转发，且没有任何逐条补发
        assert bot.apis() == []
        assert not [n for n, _ in bot.calls if n == "send_group_msg"]

    @pytest.mark.asyncio
    async def test_forward_disabled_env(self, monkeypatch):
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD", "0")
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=1,
            text=long_text(400),
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_CHUNKED
        assert "send_group_forward_msg" not in bot.apis()

    @pytest.mark.asyncio
    async def test_missing_self_id_falls_back(self, monkeypatch):
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        bot = FakeBot()
        text = long_text(400)
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=1,
            text=text,
            self_id="",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_CHUNKED
        assert bot.apis() == ["send_group_msg"] * len(split_message(text, 100))

    @pytest.mark.asyncio
    async def test_too_many_nodes_falls_back(self, monkeypatch):
        """节点上限小到无法重打包（limit=1）时，只能逐条发送。"""
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX_NODES", "2")
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=1,
            text=long_text(1000),
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_CHUNKED
        assert "send_group_forward_msg" not in bot.apis()

    @pytest.mark.asyncio
    async def test_repack_enables_forward_instead_of_spamming(self, monkeypatch):
        """M4 真实覆盖：段数超节点上限时先重打包，从而走合并转发而不是逐条刷屏。

        禁用 `_repack_chunks` 会让本用例落到 CHUNKED 而失败（原用例只断言 CHUNKED，
        正好把"重打包生效"这一行为排除在外）。
        """
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX_NODES", "5")
        monkeypatch.setenv("AGENT_REPLY_MERGE_SEGMENTS", "3")
        text = long_text(1000)  # 1000 字 → 约 10+ 段 > 5 节点上限
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=9,
            text=text,
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_FORWARD, f"应重打包后走合并转发，实际 {mode}"
        nodes = nodes_of(bot)
        assert 1 < len(nodes) <= 5, f"节点数必须被重打包压到上限内，实际 {len(nodes)}"
        joined = "".join(n.data["content"] for n in nodes).replace("\n", "")
        assert joined == text.replace("\n", ""), "重打包不得丢字或重排"

    @pytest.mark.asyncio
    async def test_single_chunk_failure_keeps_sending_rest(self, monkeypatch, caplog):
        """逐条降级时单块失败不能中断，否则用户只看到一条报错。"""
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD", "0")
        text = long_text(400)
        expected = len(split_message(text, 100))
        bot = FakeBot()
        bot.fail_send_at = 2
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=1,
            text=text,
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_CHUNKED
        assert len(bot.delivered) == expected - 1  # 只少了失败的那一块
        # F5：部分失败必须留下可 grep 的痕迹——[reply] 行的 mode=chunked 与
        # 全成功无法区分，操作侧靠这条 WARNING 捞出「发了但没发全」的回合
        assert any(
            "[reply-partial]" in r.getMessage()
            and "块发送失败" in r.getMessage()
            and r.levelno == logging.WARNING
            and f"1/{expected}" in r.getMessage()
            for r in caplog.records
        ), "部分失败没有打 WARNING，运维看不到回复少了一块"


class TestDeliverReplyFile:
    """新分层：总字数 > FORWARD_MAX 直接发 md 文件（私聊/群聊都发），失败降级回文本。"""

    @pytest.mark.asyncio
    async def test_long_private_becomes_file(self, monkeypatch):
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "200")
        text = long_text(500)
        sent = stub_file_send(monkeypatch)
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="private",
            ident=9,
            text=text,
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_FILE
        assert len(sent) == 1
        assert sent[0]["len"] == len(text)  # 附件必须是完整原文
        assert bot.apis() == []  # 超长时不再发文本/卡片，避免刷屏

    @pytest.mark.asyncio
    async def test_long_group_uploaded_as_group_file(self, monkeypatch):
        """群聊超长同样发文件（走 upload_group_file，不落盘）。"""
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "200")
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=1,
            text=long_text(500),
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_FILE
        assert bot.apis() == ["upload_group_file"]
        assert bot.group_files[0][0] == 1

    @pytest.mark.asyncio
    async def test_file_failure_falls_back_to_text(self, monkeypatch):
        """发文件失败不能让用户什么都收不到：继续走文本分层。"""
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "200")
        stub_file_send(monkeypatch, raises=RuntimeError("upload failed"))
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="private",
            ident=9,
            text=long_text(500),
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_FORWARD
        assert bot.apis() == ["send_private_forward_msg"]

    @pytest.mark.asyncio
    async def test_group_file_failure_falls_back_to_text(self, monkeypatch):
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "200")
        bot = FakeBot(fail_group_upload=True)
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=1,
            text=long_text(500),
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_FORWARD

    @pytest.mark.asyncio
    async def test_below_file_threshold_never_sends_file(self, monkeypatch):
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "5000")
        sent = stub_file_send(monkeypatch)
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="private",
            ident=9,
            text=long_text(300),
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_FORWARD
        assert sent == []

    @pytest.mark.asyncio
    async def test_file_send_receives_the_triggering_bot(self, monkeypatch):
        """多账号：附件必须由触发本次回复的 bot 发出，不能取 driver.bots 第一个。"""
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "200")
        sent = stub_file_send(monkeypatch)
        bot = FakeBot()
        await deliver_reply(
            bot,
            kind="private",
            ident=9,
            text=long_text(500),
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert sent and sent[0]["bot"] is bot


class TestDeliverReplyThrottleUse:
    @pytest.mark.asyncio
    async def test_default_throttle_instance_is_shared(self, monkeypatch):
        """回复与主动推送必须共用同一实例，否则节流形同虚设。"""
        shared = OutboundThrottle(min_interval=0, global_min_interval=0)
        monkeypatch.setattr(outbound, "_default_throttle", shared)
        acquired: list[str] = []
        original = shared.acquire

        async def spy(target):
            acquired.append(target)
            return await original(target)

        monkeypatch.setattr(shared, "acquire", spy)
        bot = FakeBot()
        await deliver_reply(bot, kind="group", ident=1, text="hi")
        assert acquired == ["group:1"]

    @pytest.mark.asyncio
    async def test_file_send_also_passes_throttle(self, monkeypatch):
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "200")
        stub_file_send(monkeypatch)
        th = OutboundThrottle(min_interval=0, global_min_interval=0)
        acquired: list[str] = []
        original = th.acquire

        async def spy(target):
            acquired.append(target)
            return await original(target)

        monkeypatch.setattr(th, "acquire", spy)
        bot = FakeBot()
        await deliver_reply(
            bot,
            kind="private",
            ident=9,
            text=long_text(500),
            self_id="10001",
            throttle=th,
        )
        # 超长走「直接发文件」，只取一次额度（不再有转发 + 附件的两次）
        assert acquired == ["private:9"]

    @pytest.mark.asyncio
    async def test_forward_acquires_quota_once_even_if_first_api_fails(
        self, monkeypatch
    ):
        """备用 API 只是同一份消息的另一种发法，不能重复记账（评审 M2）。"""
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        th = OutboundThrottle(min_interval=0, global_min_interval=0)
        acquired: list[str] = []
        original = th.acquire

        async def spy(target):
            acquired.append(target)
            return await original(target)

        monkeypatch.setattr(th, "acquire", spy)
        bot = FakeBot(fail_apis={"send_group_forward_msg": RuntimeError("unsupported")})
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=42,
            text=long_text(400),
            self_id="10001",
            throttle=th,
        )
        assert mode == MODE_FORWARD
        assert acquired == ["group:42"]


# ---------------------------------------------------------------------------
# 节流
# ---------------------------------------------------------------------------
class TestOutboundThrottle:
    @pytest.mark.asyncio
    async def test_first_send_waits_nothing(self):
        ft = FakeTime()
        th = OutboundThrottle(clock=ft.clock, sleep=ft.sleep)
        assert await th.acquire("group:1") == 0.0
        assert ft.slept == []

    @pytest.mark.asyncio
    async def test_same_target_spaced_by_min_interval(self):
        ft = FakeTime()
        th = OutboundThrottle(
            min_interval=1.0,
            global_min_interval=0.0,
            per_window=0,
            clock=ft.clock,
            sleep=ft.sleep,
        )
        await th.acquire("group:1")
        assert await th.acquire("group:1") == pytest.approx(1.0)

    @pytest.mark.asyncio
    async def test_different_targets_share_global_interval(self):
        ft = FakeTime()
        th = OutboundThrottle(
            min_interval=0.0,
            global_min_interval=0.5,
            per_window=0,
            clock=ft.clock,
            sleep=ft.sleep,
        )
        await th.acquire("group:1")
        assert await th.acquire("group:2") == pytest.approx(0.5)

    @pytest.mark.asyncio
    async def test_per_window_cap_delays_next(self):
        ft = FakeTime()
        th = OutboundThrottle(
            min_interval=0.0,
            global_min_interval=0.0,
            per_window=2,
            window=60.0,
            max_wait=120.0,
            clock=ft.clock,
            sleep=ft.sleep,
        )
        await th.acquire("group:1")
        await th.acquire("group:1")
        assert await th.acquire("group:1") == pytest.approx(60.0)

    @pytest.mark.asyncio
    async def test_per_window_cap_is_soft_under_default_max_wait(self):
        """窗口上限是软的：最多等 max_wait 就放行（但最小间隔仍然生效，见下一个用例）。"""
        ft = FakeTime()
        th = OutboundThrottle(
            min_interval=0.0,
            global_min_interval=0.0,
            per_window=1,
            window=60.0,
            max_wait=10.0,
            clock=ft.clock,
            sleep=ft.sleep,
        )
        await th.acquire("group:1")
        assert await th.acquire("group:1") == pytest.approx(10.0)

    @pytest.mark.asyncio
    async def test_min_interval_survives_window_overflow(self):
        """评审 H1：越过窗口上限后，最小间隔**不能**被一起丢掉（旧实现会瞬时放行 21 条）。"""
        ft = FakeTime()
        th = OutboundThrottle(
            min_interval=1.0,
            global_min_interval=0.0,
            per_window=2,
            window=60.0,
            max_wait=10.0,
            clock=ft.clock,
            sleep=ft.sleep,
        )
        stamps = []
        for _ in range(6):
            await th.acquire("group:1")
            stamps.append(ft.t)
        assert stamps[1] - stamps[0] == pytest.approx(1.0)
        gaps = [round(b - a, 6) for a, b in zip(stamps, stamps[1:], strict=False)]
        assert all(g > 0 for g in gaps), gaps  # 任何相邻两条都不得落在同一时刻
        assert max(gaps) <= 10.0  # 但也不因为窗口上限而无限期等待

    @pytest.mark.asyncio
    async def test_window_slides(self, caplog):
        ft = FakeTime()
        th = OutboundThrottle(
            min_interval=0.0,
            global_min_interval=0.0,
            per_window=1,
            window=10.0,
            clock=ft.clock,
            sleep=ft.sleep,
        )
        await th.acquire("group:1")
        ft.t += 10.0  # 窗口自然滚过
        assert await th.acquire("group:1") == 0.0
        # 原断言是 `"超过软上限" not in caplog.text`——该字符串全仓不存在，恒真。
        # 这里改为真实约束：这条路径（窗口自然滚动）不应产生任何 WARNING。
        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert warnings == [], [r.getMessage() for r in warnings]

    @pytest.mark.asyncio
    async def test_frozen_clock_terminates_and_records(self, caplog):
        """时钟不前进（注入时钟/异常时钟）时必须有限返回，不能死循环；放行后仍要记账。"""
        th = OutboundThrottle(
            min_interval=5.0,
            global_min_interval=0.0,
            per_window=0,
            max_wait=2.0,
            clock=lambda: 1000.0,
            sleep=_never_advancing_sleep,
        )
        await th.acquire("group:1")
        waited = await th.acquire("group:1")
        assert waited > 0
        assert "轮内仍未满足间隔" in caplog.text
        assert th._global.last == 1000.0  # 放行也要记账

    @pytest.mark.asyncio
    async def test_queue_time_is_not_counted_but_serialized(self):
        """返回值只含自身等待；同 target 并发仍然被串行化（首条 0，其余依次等待）。"""
        ft = FakeTime()
        th = OutboundThrottle(
            min_interval=1.0,
            global_min_interval=0.0,
            per_window=0,
            clock=ft.clock,
            sleep=ft.sleep,
        )
        results = await asyncio.gather(*(th.acquire("group:1") for _ in range(3)))
        assert sum(results) == pytest.approx(2.0)
        assert ft.t == pytest.approx(1002.0)

    def test_wait_for_has_no_side_effects(self):
        ft = FakeTime()
        th = OutboundThrottle(
            min_interval=1.0,
            global_min_interval=0.0,
            per_window=0,
            clock=ft.clock,
            sleep=ft.sleep,
        )
        assert th.wait_for("group:never-seen") == 0.0
        assert th._targets == {}  # 不为没见过的 target 建桶
        assert th.wait_for("group:never-seen") == 0.0

    @pytest.mark.asyncio
    async def test_target_table_is_bounded(self):
        """长期运行的机器人会见到大量会话，target 表必须有界（评审 M3）。"""
        ft = FakeTime()
        th = OutboundThrottle(
            min_interval=0.0,
            global_min_interval=0.0,
            per_window=0,
            max_targets=3,
            clock=ft.clock,
            sleep=ft.sleep,
        )
        for i in range(20):
            await th.acquire(f"group:{i}")
        assert len(th._targets) <= 3
        assert len(th._locks) <= 3

    @pytest.mark.asyncio
    async def test_clock_going_backwards_is_clamped(self):
        """时钟回拨不能让记账时间倒退、也不能让窗口记录无界增长。"""
        state = {"t": 1000.0}

        def clock():
            return state["t"]

        async def sleep(seconds):
            state["t"] += seconds

        th = OutboundThrottle(
            min_interval=1.0,
            global_min_interval=0.0,
            per_window=2,
            window=60.0,
            max_wait=0.0,
            clock=clock,
            sleep=sleep,
        )
        for _ in range(100):
            state["t"] -= 10.0  # 每次调用前回拨 10s
            await th.acquire("group:1")
        hist = list(th._targets["group:1"].history)
        assert hist == sorted(hist)  # 记账时间不倒退
        assert len(hist) <= 61  # 由 window/min_interval 约束，不随调用次数线性增长
        assert th.wait_for("group:1") <= 60.0

    @pytest.mark.asyncio
    async def test_wait_for_does_not_record(self):
        ft = FakeTime()
        th = OutboundThrottle(
            min_interval=1.0,
            global_min_interval=0.0,
            per_window=0,
            clock=ft.clock,
            sleep=ft.sleep,
        )
        assert th.wait_for("group:1") == 0.0
        assert th.wait_for("group:1") == 0.0
        await th.acquire("group:1")
        assert th.wait_for("group:1") == pytest.approx(1.0)

    def test_reset_clears_state(self):
        ft = FakeTime()
        th = OutboundThrottle(
            min_interval=1.0,
            global_min_interval=0.0,
            per_window=0,
            clock=ft.clock,
            sleep=ft.sleep,
        )
        th._bucket("group:1").record(ft.t)
        th.reset()
        assert th.wait_for("group:1") == 0.0


async def _never_advancing_sleep(seconds: float) -> None:
    return None


# ---------------------------------------------------------------------------
# Sink 共用节流
# ---------------------------------------------------------------------------
class TestSinkThrottle:
    @pytest.mark.asyncio
    async def test_acquire_happens_before_send(self, monkeypatch):
        from plugins.qq_agent_adapter.sink import Sink

        order: list[str] = []

        class RecordingThrottle:
            async def acquire(self, target):
                order.append(f"acquire:{target}")
                return 0.0

        class Bot:
            async def send_group_msg(self, **kwargs):
                order.append("send")

        sink = Sink(throttle=RecordingThrottle())
        monkeypatch.setattr(sink, "_bots", lambda: [Bot()])
        assert await sink.send("group:777", "提醒") is True
        assert order == ["acquire:group:777", "send"]  # 顺序：先取额度再发送

    @pytest.mark.asyncio
    async def test_retries_next_bot_on_failure(self, monkeypatch):
        from plugins.qq_agent_adapter.sink import Sink

        acquired: list[str] = []

        class Bot:
            def __init__(self, ok):
                self.ok = ok

            async def send_group_msg(self, **kwargs):
                if not self.ok:
                    raise RuntimeError("boom")

        class Throttle:
            async def acquire(self, target):
                acquired.append(target)
                return 0.0

        sink = Sink(throttle=Throttle())
        monkeypatch.setattr(sink, "_bots", lambda: [Bot(False), Bot(True)])
        assert await sink.send("group:1", "提醒") is True
        # 换 bot 重试是同一逻辑投递的内部细节：额度只取一次（评审 M1）
        assert acquired == ["group:1"]

    @pytest.mark.asyncio
    async def test_uncertain_is_not_retried_on_next_bot(self, monkeypatch):
        """REVIEW-63f9444..858afcc 遗留：uncertain（超时/断连）绝不换 bot 重发。"""
        from plugins.qq_agent_adapter.sink import Sink

        tried: list[str] = []

        class TimeoutBot:
            async def send_group_msg(self, **kwargs):
                tried.append("timeout-bot")
                raise TimeoutError("ws timeout after send")

        class OkBot:
            async def send_group_msg(self, **kwargs):
                tried.append("ok-bot")

        class Throttle:
            async def acquire(self, target):
                return 0.0

        sink = Sink(throttle=Throttle())
        monkeypatch.setattr(sink, "_bots", lambda: [TimeoutBot(), OkBot()])
        # 请求已发出、响应丢失：bot1 可能已送达，换 bot 就是重复投递
        assert await sink.send("group:1", "提醒") is False
        assert tried == ["timeout-bot"]
        assert await sink.send_once("group:1", "提醒") == "uncertain"

    @pytest.mark.asyncio
    async def test_send_has_no_retry_logic_of_its_own(self):
        """send() 只允许委托 send_once：自带 bot 循环就会绕过三态判据。

        历史上 send() 里残留了一份 send_once 之前的旧布尔实现（11 条不可达语句），
        一旦提前 return 被移除/重排，uncertain 会被当成确定性失败换 bot 重发。
        """
        import ast
        import inspect
        import textwrap

        from plugins.qq_agent_adapter.sink import Sink

        src = textwrap.dedent(inspect.getsource(Sink.send))
        tree = ast.parse(src)
        func = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef))
        # 除 docstring 外唯一语句必须是 return（委托 send_once）：
        # 不能有循环/异常处理/日志/提前 return 等任何自带投递逻辑
        stmts = [
            s
            for s in func.body
            if not (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))
        ]
        assert len(stmts) == 1 and isinstance(stmts[0], ast.Return), [
            type(s).__name__ for s in stmts
        ]
        src = inspect.getsource(Sink.send)
        assert "send_group_msg" not in src
        assert "_bots()" not in src

    @pytest.mark.asyncio
    async def test_all_bots_failed_returns_false(self, monkeypatch):
        from plugins.qq_agent_adapter.sink import Sink

        class Bot:
            async def send_group_msg(self, **kwargs):
                raise RuntimeError("boom")

        class Throttle:
            async def acquire(self, target):
                return 0.0

        sink = Sink(throttle=Throttle())
        monkeypatch.setattr(sink, "_bots", lambda: [Bot()])
        assert await sink.send("group:1", "提醒") is False

    @pytest.mark.asyncio
    async def test_bad_targets_are_rejected(self, monkeypatch):
        from plugins.qq_agent_adapter.sink import Sink

        sink = Sink()
        assert await sink.send("group:abc", "x") is False
        assert await sink.send("channel:1", "x") is False
        assert await sink.send("", "x") is False

    @pytest.mark.asyncio
    async def test_no_bot_connected(self, monkeypatch):
        from plugins.qq_agent_adapter.sink import Sink

        sink = Sink()
        monkeypatch.setattr(sink, "_bots", lambda: [])
        assert await sink.send("group:1", "x") is False

    @pytest.mark.asyncio
    async def test_sink_falls_back_to_default_throttle(self):
        from plugins.qq_agent_adapter.sink import Sink

        sink = Sink()
        assert sink._throttle_obj() is outbound.default_throttle()


class TestChunkCountOverflowM4:
    """REVIEW-f6dffcc..08006e7.md 的 M4：段数超过节点上限时**不得**退化成几十条连发。

    split_message 的贪心装填遇到长段会先 flush 再硬切，段数可达 ceil(len/SINGLE_MAX)
    的 ~2.9 倍；默认配置下 1456 字实测切出 42 段，而 NODES=30 → 逐条 42 条。
    """

    @pytest.mark.asyncio
    async def test_overflow_is_repacked_into_a_forward_card(self, monkeypatch):
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "5000")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX_NODES", "5")
        text = long_text(1000)
        assert len(split_message(text, 100)) > 5  # 前提：确实超上限

        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=1,
            text=text,
            self_id="10001",
            nickname="助手",
            throttle=no_wait_throttle(),
        )

        assert mode == MODE_FORWARD, "超上限仍回落逐条 → 刷屏"
        nodes = nodes_of(bot)
        assert 1 < len(nodes) <= 5, f"节点数 {len(nodes)} 未收敛到上限内"
        assert "".join(n.data["content"] for n in nodes).replace(
            "\n", ""
        ) == text.replace("\n", "")

    @pytest.mark.asyncio
    async def test_overflow_with_forward_disabled_still_bounded(self, monkeypatch):
        """转发被关闭时也要有上界：最多节点上限条消息，而不是 42 条。"""
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "5000")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX_NODES", "5")
        monkeypatch.setenv("AGENT_REPLY_FORWARD", "0")
        text = long_text(1000)

        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=1,
            text=text,
            self_id="10001",
            throttle=no_wait_throttle(),
        )

        assert mode == MODE_CHUNKED
        sent = [kw["message"] for name, kw in bot.calls if name == "send_group_msg"]
        assert len(sent) <= 5, f"逐条条数 {len(sent)} 超过节点上限"
        assert "".join(sent).replace("\n", "") == text.replace("\n", "")

    def test_repack_preserves_every_character(self):
        chunks = ["甲" * 10, "乙" * 10, "丙" * 10, "丁" * 10, "戊" * 10]
        packed = outbound._repack_chunks(chunks, 3)
        assert len(packed) == 3
        assert "".join(packed).replace("\n", "") == "".join(chunks)

    def test_repack_keeps_paragraph_separator(self):
        chunks = [f"第{i}段" for i in range(31)]
        packed = outbound._repack_chunks(chunks, 30)
        assert len(packed) == 30
        assert "\n" in packed[-1]
        assert "第29段\n第30段" in packed[-1]

    def test_repack_noop_when_within_limit(self):
        chunks = ["a", "b", "c"]
        assert outbound._repack_chunks(chunks, 3) == chunks
        assert outbound._repack_chunks(chunks, 10) == chunks


class TestFileUncertainM6:
    """REVIEW-f6dffcc..08006e7.md 的 M6：文件「结果未知」时不得降级重发全文。"""

    @pytest.mark.asyncio
    async def test_group_upload_timeout_does_not_resend_text(self, monkeypatch):
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "200")
        bot = FakeBot(group_upload_error=TimeoutError("upload timed out"))
        text = long_text(500)

        mode = await deliver_reply(
            bot,
            kind="group",
            ident=1,
            text=text,
            self_id="10001",
            throttle=no_wait_throttle(),
        )

        assert mode == outbound.MODE_FILE_UNCONFIRMED
        # 一条都不能补发：否则同一份内容用户会收到两遍
        assert not [
            name
            for name, _ in bot.calls
            if name in ("send_group_msg", "send_group_forward_msg", "send_forward_msg")
        ]
        assert bot.delivered == []

    @pytest.mark.asyncio
    async def test_private_file_timeout_does_not_resend_text(self, monkeypatch):
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "200")
        stub_file_send(monkeypatch, raises=TimeoutError("upload timed out"))
        bot = FakeBot()

        mode = await deliver_reply(
            bot,
            kind="private",
            ident=9,
            text=long_text(500),
            self_id="10001",
            throttle=no_wait_throttle(),
        )

        assert mode == outbound.MODE_FILE_UNCONFIRMED
        assert bot.calls == []

    @pytest.mark.asyncio
    async def test_private_file_uncertain_marker_does_not_resend_text(
        self, monkeypatch
    ):
        """file_sender 内部把超时压成 FILE_UNCERTAIN 前缀时，同样不能重发。"""
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "200")

        async def fake(user_id, content, filename="report.md", *, bot=None):
            return "FILE_UNCERTAIN: 协议端 上传结果未确认：timed out"

        monkeypatch.setattr("agentcore.skills.file_sender.send_markdown_file", fake)
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="private",
            ident=9,
            text=long_text(500),
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert mode == outbound.MODE_FILE_UNCONFIRMED
        assert bot.calls == []

    @pytest.mark.asyncio
    async def test_file_send_uses_declared_filename(self, monkeypatch):
        """M8：filename 此前是死变量（声明 reply.md，实际发 report.md）。"""
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "200")
        sent = stub_file_send(monkeypatch)
        bot = FakeBot()
        await deliver_reply(
            bot,
            kind="private",
            ident=9,
            text=long_text(500),
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert sent and sent[0]["filename"] == "reply.md"


class TestGroupFileSwitchM7:
    """REVIEW-f6dffcc..08006e7.md 的 M7：群文件投递必须有开关。

    群文件长期留存（不随消息撤回、后入群成员可下载）；关掉后应回落成合并转发卡片，
    仍然只发**一条**消息，不刷屏。
    """

    @pytest.mark.asyncio
    async def test_group_file_disabled_falls_back_to_forward_card(self, monkeypatch):
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "200")
        monkeypatch.setenv("AGENT_REPLY_FILE_IN_GROUP", "0")
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=1,
            text=long_text(500),
            self_id="10001",
            nickname="助手",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_FORWARD
        assert "upload_group_file" not in bot.apis()

    @pytest.mark.asyncio
    async def test_group_file_default_is_still_upload(self, monkeypatch):
        """默认保持既有行为（发群文件），避免无声改变部署表现。"""
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "200")
        monkeypatch.delenv("AGENT_REPLY_FILE_IN_GROUP", raising=False)
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=1,
            text=long_text(500),
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_FILE
        assert bot.apis() == ["upload_group_file"]

    @pytest.mark.asyncio
    async def test_switch_does_not_affect_private(self, monkeypatch):
        """开关只管群聊：私聊超长仍走文件（私聊不存在群文件留存问题）。"""
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "200")
        monkeypatch.setenv("AGENT_REPLY_FILE_IN_GROUP", "0")
        stub_file_send(monkeypatch)
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="private",
            ident=9,
            text=long_text(500),
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_FILE


def paragraphs(n: int) -> str:
    """n 段各约 100 字的文本 → 恰好切成 n 段（用于段数边界断言）。"""
    return "\n\n".join(f"第{i:02d}段" + "内容" * 24 + "。" for i in range(1, n + 1))


class TestLayerBoundariesM13:
    """REVIEW-f6dffcc..08006e7.md 的 M13：分层边界此前无断言守护（变异逃逸）。

    - 「段数 <= MERGE_SEGMENTS 逐条」的 ``>`` 变异成 ``>=`` → 逃逸
    - 文件阈值 ``>`` 变异成 ``>=`` → 逃逸
    - 群文件载荷（base64 内容 / name）被改错 → 逃逸
    """

    @pytest.mark.asyncio
    async def test_three_chunks_stay_sequential_and_four_become_card(self, monkeypatch):
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "100000")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX_NODES", "100")

        three = paragraphs(3)
        assert len(split_message(three, 100)) == 3  # 前提：恰好 3 段
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=1,
            text=three,
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_CHUNKED
        assert bot.apis() == ["send_group_msg"] * 3

        # 2026-11-17 起空行 = 语义边界：纯语义短段（每段 ≤ SINGLE_MAX、无硬切）
        # 逐条上限放宽到 SHORT_BURST_SEGMENTS(6)——真人连发五六条短消息是正常
        # 节奏，第 4 条就折叠成卡片会把「逐条发」的语义切断。paragraphs(4) 每段
        # 53 字恰好落进这个例外，因此 4 段仍逐条；7 段（超过例外上限）才变卡片。
        four = paragraphs(4)
        assert len(split_message(four, 100)) == 4  # 前提：恰好 4 段
        bot2 = FakeBot()
        mode2 = await deliver_reply(
            bot2,
            kind="group",
            ident=1,
            text=four,
            self_id="10001",
            nickname="助手",
            throttle=no_wait_throttle(),
        )
        assert mode2 == MODE_CHUNKED
        assert bot2.apis() == ["send_group_msg"] * 4

        six = paragraphs(6)
        bot6 = FakeBot()
        mode6 = await deliver_reply(
            bot6,
            kind="group",
            ident=1,
            text=six,
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert mode6 == MODE_CHUNKED
        assert bot6.apis() == ["send_group_msg"] * 6

        seven = paragraphs(7)
        bot3 = FakeBot()
        mode3 = await deliver_reply(
            bot3,
            kind="group",
            ident=1,
            text=seven,
            self_id="10001",
            nickname="助手",
            throttle=no_wait_throttle(),
        )
        assert mode3 == MODE_FORWARD
        assert bot3.apis() == ["send_group_forward_msg"]

    @pytest.mark.asyncio
    async def test_hardcut_long_text_four_chunks_become_card(self, monkeypatch):
        """非语义分段（无空行、硬切成 4 块）不走短段例外，仍按 3 段阈值折叠。

        变异哨兵：把 _is_semantic_burst 改成恒 True，本用例必须红——
        技术长文的硬切块逐条连发就是 M13 要防的刷屏。
        """
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "100000")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX_NODES", "100")

        text = "。".join(f"第{i:02d}块" + "内容" * 30 for i in range(1, 5)) + "。"
        chunks = split_message(text, 100)
        assert len(chunks) >= 4  # 前提：硬切出至少 4 块（无空行边界）
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=1,
            text=text,
            self_id="10001",
            nickname="助手",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_FORWARD
        assert bot.apis() == ["send_group_forward_msg"]

    @pytest.mark.asyncio
    async def test_file_threshold_is_strictly_greater(self, monkeypatch):
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "1500")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX_NODES", "100")

        at_limit = "甲" * 1500
        assert len(at_limit) == forward_max()  # 前提：正好等于阈值
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=1,
            text=at_limit,
            self_id="10001",
            nickname="助手",
            throttle=no_wait_throttle(),
        )
        assert mode != MODE_FILE, "等于阈值不应发文件（判据必须是严格大于）"
        assert "upload_group_file" not in bot.apis()

        over = "甲" * 1501
        bot2 = FakeBot()
        mode2 = await deliver_reply(
            bot2,
            kind="group",
            ident=1,
            text=over,
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert mode2 == MODE_FILE
        assert bot2.apis() == ["upload_group_file"]

    @pytest.mark.asyncio
    async def test_group_file_payload_is_complete_and_named(self, monkeypatch):
        """群文件载荷必须是**完整原文的 base64**，文件名固定 reply.md。"""
        import base64 as _b64

        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "100")
        monkeypatch.setenv("AGENT_REPLY_FORWARD_MAX", "200")
        import os as _os

        _os.environ.pop("AGENT_REPLY_FILE_IN_GROUP", None)
        text = long_text(500)
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=1,
            text=text,
            self_id="10001",
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_FILE
        ((group_id, payload, name),) = bot.group_files
        assert group_id == 1
        assert name == "reply.md"
        assert payload.startswith("base64://")
        decoded = _b64.b64decode(payload.removeprefix("base64://")).decode("utf-8")
        assert decoded == text


class TestTableToImage:
    """MD 表格 → 图片投递：QQ 不渲染 Markdown，纯文本表格竖线错位（实测观感极差）。

    交付语义：图片先发（base64:// PNG），表格文本从剩余回复中移除；剩余文本
    继续走原有分层。渲染失败时表格拼回文本——宁可错位也不丢内容。
    """

    TABLE = "| 职业 | 圣聆初雪 |\n|---|---|\n| 定位 | 六星阵法术师 |"

    @pytest.mark.asyncio
    async def test_table_only_reply_sends_image(self):
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=777,
            text=self.TABLE,
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_TABLE_IMAGE
        assert len(bot.delivered) == 1
        msg = bot.delivered[0][1]
        assert getattr(msg, "type", None) == "image"
        import base64 as _b64

        raw = _b64.b64decode(msg.data["file"].removeprefix("base64://"))
        assert raw[:8] == b"\x89PNG\r\n\x1a\n"

    @pytest.mark.asyncio
    async def test_text_plus_table_sends_image_then_text(self):
        text = "简单说：初雪是启动慢的控制炮。\n\n" + self.TABLE
        bot = FakeBot()
        await deliver_reply(
            bot,
            kind="group",
            ident=777,
            text=text,
            throttle=no_wait_throttle(),
        )
        assert len(bot.delivered) == 2
        assert getattr(bot.delivered[0][1], "type", None) == "image"
        assert isinstance(bot.delivered[1][1], str)
        assert "初雪" in bot.delivered[1][1]
        assert "|" not in bot.delivered[1][1]  # 表格文本已移除，不重复出现

    @pytest.mark.asyncio
    async def test_private_table_uses_private_api(self):
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="private",
            ident=123,
            text=self.TABLE,
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_TABLE_IMAGE
        assert bot.apis() == ["send_private_msg"]
        assert getattr(bot.delivered[0][1], "type", None) == "image"

    @pytest.mark.asyncio
    async def test_render_failure_falls_back_to_text(self, monkeypatch):
        """渲染失败（无字体）时表格拼回文本——宁可错位也不丢内容。"""
        monkeypatch.setattr(outbound, "render_table_png", lambda t: None)
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=777,
            text=self.TABLE,
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_SINGLE
        assert len(bot.delivered) == 1
        assert "|" in bot.delivered[0][1]

    @pytest.mark.asyncio
    async def test_disabled_keeps_plain_text(self, monkeypatch):
        monkeypatch.setenv("AGENT_TABLE_TO_IMAGE", "0")
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=777,
            text=self.TABLE,
            throttle=no_wait_throttle(),
        )
        assert mode == MODE_SINGLE
        assert "|" in bot.delivered[0][1]


class TestTableToImageHardening:
    """评审 H-1/M-1/L-1 修复后的守卫：渲染不阻塞事件循环、逐表异常隔离、
    每回复表数上限。"""

    @staticmethod
    def _big_table(cols=15, rows=40):
        header = "|" + "|".join(f"列{i}" for i in range(cols)) + "|"
        sep = "|" + "|".join("---" for _ in range(cols)) + "|"
        body = "\n".join(
            "|" + "|".join(f"中文内容测试{r}" for _ in range(cols)) + "|"
            for r in range(rows)
        )
        return f"前言。\n\n{header}\n{sep}\n{body}"

    @pytest.mark.asyncio
    async def test_render_does_not_block_event_loop(self):
        """评审 H-1：渲染走 to_thread——渲染期间心跳（10ms）不得被拖到 200ms+。"""
        import time as _time

        ticks: list[float] = []

        async def heartbeat():
            last = _time.perf_counter()
            while True:
                await asyncio.sleep(0.01)
                now = _time.perf_counter()
                ticks.append(now - last)
                last = now

        hb = asyncio.create_task(heartbeat())
        try:
            bot = FakeBot()
            await deliver_reply(
                bot,
                kind="group",
                ident=777,
                text=self._big_table(),
                throttle=no_wait_throttle(),
            )
        finally:
            hb.cancel()
        # 主信号（不依赖机器负载）：旧缺陷下渲染**独占**事件循环，心跳一次都跑不成。
        assert ticks, "心跳任务应至少跑过几次（0 次 = 事件循环被完全占住）"
        assert len(ticks) >= 5, f"心跳只跑了 {len(ticks)} 次，事件循环几乎被占死"
        # 次信号（时序）：原缺陷是 30×50 全中文实测 7.3s；阈值 0.5s 仍保留 ~14× 裕度，
        # 同时避免全量套件负载下的调度抖动导致偶发假红（实测在本机全量跑中出现过 1 次）。
        worst = max(ticks)
        assert worst < 0.5, (
            f"渲染阻塞了事件循环：心跳最大间隔 {worst * 1000:.0f}ms（应 <500ms）"
        )

    @pytest.mark.asyncio
    async def test_render_exception_falls_back_to_text(self, monkeypatch):
        """评审 M-1/L-1：渲染异常必须降级为纯文本，不冒泡吞掉整条回复。"""
        # 显式锁定切分阈值：拼回文本约 130 字，在默认 100 字下会被切成多段
        # （mode 变 chunked）。本地 .env 的 AGENT_REPLY_SINGLE_MAX=300 曾让本用例
        # 隐性依赖环境配置——CI 无 .env 时复现失败（评审回归的教训：测试不依赖
        # 开发者机器的 .env）
        monkeypatch.setenv("AGENT_REPLY_SINGLE_MAX", "500")

        def boom(tbl):
            raise ValueError("cannot write empty image")

        monkeypatch.setattr(outbound, "render_table_png", boom)
        bot = FakeBot()
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=777,
            text=self._big_table(cols=3, rows=3),
            throttle=no_wait_throttle(),
        )
        # 表格拼回文本，不抛异常，用户仍收到内容。2026-11-17 起空行 = 消息边界，
        # 拼回后的说明文字与表格分两条发（表格独立成条，不再与说明挤一条）
        assert mode == MODE_CHUNKED
        assert len(bot.delivered) == 2
        assert bot.delivered[0][1].strip() == "前言。"
        assert "|" in "".join(m for _, m in bot.delivered)

    @pytest.mark.asyncio
    async def test_send_exception_continues_delivery(self, monkeypatch):
        """评审 L-1：图片发送失败记日志继续，不吞掉剩余文本。"""
        from plugins.qq_agent_adapter.outbound import DEFAULT_MAX_TABLES_PER_REPLY

        n = DEFAULT_MAX_TABLES_PER_REPLY + 2
        tables = "\n\n".join(f"| 表{i} |\n|---|\n| v{i} |" for i in range(n))
        bot = FakeBot()
        monkeypatch.setattr(
            outbound,
            "_send_image",
            _raising_send,  # 全部发送失败
        )
        mode = await deliver_reply(
            bot,
            kind="group",
            ident=777,
            text=f"前言。\n\n{tables}",
            throttle=no_wait_throttle(),
        )
        # 不抛异常；超出上限的表 + 全部原表降级纯文本后照常投递
        assert "前言" in (bot.delivered[0][1] if bot.delivered else "")
        assert mode in (MODE_SINGLE, MODE_CHUNKED)


async def _raising_send(bot, kind, ident, png, throttle=None):
    raise RuntimeError("send boom")


class TestMaxWaitReleaseWarning:
    """M（REVIEW-6745556..d730827）：等满 max_wait 放行必须有 WARNING——
    97692c3 文档声称「该分支会记一条 WARNING」曾与实现不符（等满放行静默），
    修法选了「补真实日志」而非改文档：排查「这条为什么发慢了 10 秒」需要
    可见信号。正常路径（waited=0）不得打日志防刷屏。"""

    @pytest.mark.asyncio
    async def test_full_wait_release_warns(self, caplog):
        import logging

        ft = FakeTime()
        th = OutboundThrottle(
            min_interval=0.0,
            global_min_interval=0.0,
            per_window=1,
            window=60.0,
            max_wait=10.0,
            clock=ft.clock,
            sleep=ft.sleep,
        )
        await th.acquire("group:1")
        with caplog.at_level(
            logging.WARNING, logger="plugins.qq_agent_adapter.outbound"
        ):
            waited = await th.acquire("group:1")
        # 窗口分量等满软上限后放行
        assert waited == pytest.approx(10.0)
        assert any(
            "软上限" in r.message and "group:1" in r.message for r in caplog.records
        ), caplog.text

    @pytest.mark.asyncio
    async def test_immediate_release_does_not_warn(self, caplog):
        import logging

        ft = FakeTime()
        th = OutboundThrottle(clock=ft.clock, sleep=ft.sleep)
        with caplog.at_level(
            logging.WARNING, logger="plugins.qq_agent_adapter.outbound"
        ):
            assert await th.acquire("group:1") == 0.0
        assert not [r for r in caplog.records if "软上限" in r.message]
