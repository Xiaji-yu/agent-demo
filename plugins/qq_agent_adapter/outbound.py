"""出站投递：节流 + 长回复分层（单条 / 合并转发 / 合并转发 + 文件）。

**为什么要分层**：QQ 对发言频率敏感。把一条长回复硬切成 N 条连发，既打断阅读，
也把自己暴露在风控面里。合并转发（OneBot ``send_group_forward_msg`` /
``send_private_forward_msg``）把 N 段合成**一条**消息（群视角是一个「聊天记录」
卡片），发言次数从 N 降到 1，且文本仍可选中/复制/搜索——比"渲染成图片"划算得多。

阈值分层（长度阈值由环境变量覆盖；纯语义短段上限固定为 6）
----------------------------------------------------------------
- 总字数 ``> AGENT_REPLY_FORWARD_MAX``（默认 **1500**）→ **直接发 md 文件**
  （私聊走 file_sender，群聊走 ``upload_group_file``）。超长内容发文件比刷屏或超大卡片都合适；
  发文件失败会降级回下面的文本分层，不让用户什么都收不到
- 段数 ``<= AGENT_REPLY_MERGE_SEGMENTS``（默认 **3**）→ 逐条文本（每段约
  ``AGENT_REPLY_SINGLE_MAX`` = 100 字）。少发几条更像真人，也降低风控面
- **纯语义短段例外（2026-11-17）**：chunks 恰好是空行分隔的语义段（无硬切痕迹）
  且段数 ``<= SHORT_BURST_SEGMENTS``（6）→ 仍逐条——LLM 按人格写成多条短消息
  （每条 20–50 字）时，第 4 条就折叠成卡片会把「逐条发」的语义切断；真人连发
  五六条短消息本来就是正常节奏
- 段数超过上述上限 → 合并转发成**一张卡片**（节点上限 ``AGENT_REPLY_FORWARD_MAX_NODES``，
  默认 30——100 字/段时 1500 字约 15 段，上限必须跟得上）。**段数超过节点上限时先均匀
  重打包到至多节点上限段**（M4）：``split_message`` 遇到长段会先 flush 再硬切，实测
  1456 字能切出 42 段，不重打包就会退化成 42 条连发

**为什么每段只 100 字**：QQ 单条消息虽有更大的字面上限，但人类不会一次发一大段；
按 100 字左右切分并按段数决定「逐条 / 卡片 / 文件」，既保留可读性，也不把自己暴露在风控面里。

**硬降级**：合并转发判定为「确定没发出去」时回落逐条发送——收不到回复比风控严重。
但**超时/连接断开不算「确定没发出去」**：请求可能已经送达，只是响应丢了，此时一律
不重发，返回 ``forward-unconfirmed`` / ``file-unconfirmed`` 并打 ERROR 日志（宁可少发一次，
也不要重复刷屏）。发文件同理走三态（M6）：只有确定失败才降级发全文。

节流
----
所有出站都过 :class:`OutboundThrottle`：per-target 最小间隔 + 每窗口条数上限，
外加一个**全局（账号级）最小间隔**。QQ 风控是按账号计的，只做 per-target 不足以
压住「多个群同时被推送」这类瞬时并发。

时钟与 sleep 可注入，测试不必真的等待。
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import time
from collections import deque

from agentcore import identity
from agentcore.render.table import render_table_png, split_tables

logger = logging.getLogger(__name__)

try:  # 与 file_sender 一致：NoneBot 未初始化时仍可导入（测试/纯解析场景）
    from nonebot.adapters.onebot.v11 import MessageSegment
except Exception:  # pragma: no cover - 依赖缺失时的降级
    MessageSegment = None

DEFAULT_SINGLE_MAX = 100  # 每段目标长度（切分粒度）：太长像刷屏且易触发风控
DEFAULT_MERGE_SEGMENTS = 3  # 段数**超过**它才合并转发；不超过就逐条发（更像真人）
# 纯语义短段（LLM 按空行写成的多条短消息，无硬切痕迹）的逐条上限：
# 真人连发五六条短消息是正常节奏，这个规模内不折叠成合并转发卡片
DEFAULT_SHORT_BURST_SEGMENTS = 6
DEFAULT_FORWARD_MAX = 1500  # 总字数超过它 → 直接发 md 文件，不再发文本/卡片
DEFAULT_MAX_NODES = 30  # 合并转发节点上限（100 字/段时 1500 字≈15 段，故放宽）
DEFAULT_MIN_INTERVAL = 1.0
DEFAULT_GLOBAL_MIN_INTERVAL = 0.4
DEFAULT_PER_WINDOW = 20
DEFAULT_WINDOW = 60.0
DEFAULT_MAX_WAIT = 10.0
DEFAULT_MAX_TARGETS = 4096
# 每条回复最多渲染为图片的表格数（评审 M-1：一条回复 N 张表则渲染耗时 N 倍）
DEFAULT_MAX_TABLES_PER_REPLY = 5

MODE_SINGLE = "single"
MODE_FORWARD = "forward"
MODE_CHUNKED = "chunked"
MODE_FILE = "file"
MODE_TABLE_IMAGE = "table-image"
MODE_TEXT_IMAGE = "text-image"
MODE_UNCONFIRMED = "forward-unconfirmed"
# 发文件的结果未知（超时/断连）：可能已送达，**刻意不重发**
MODE_FILE_UNCONFIRMED = "file-unconfirmed"

# _try_forward / _send_file 共用的三态结果：只有 FAILED 才允许降级重发，UNCERTAIN 一律不重发
FORWARD_OK = "ok"
FORWARD_FAILED = "failed"
FORWARD_UNCERTAIN = "uncertain"


# ---------------------------------------------------------------------------
# 配置读取（每次调用时读，测试可 monkeypatch 环境变量）
# ---------------------------------------------------------------------------
def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("%s=%r 不是整数，回退默认值 %s", name, raw, default)
        return default
    if value < minimum:
        logger.warning(
            "%s=%s 小于下限 %s，回退默认值 %s", name, value, minimum, default
        )
        return default
    return value


def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("%s=%r 不是数字，回退默认值 %s", name, raw, default)
        return default
    if value < minimum:
        logger.warning(
            "%s=%s 小于下限 %s，回退默认值 %s", name, value, minimum, default
        )
        return default
    return value


def _env_bool(name: str, default: bool = True) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    if raw in {"0", "false", "no", "off"}:
        return False
    if raw in {"1", "true", "yes", "on"}:
        return True
    # 脏值回落默认并留痕（评审 L-7：旧实现把任意非假值当真，
    # "AGENT_TABLE_TO_IMAGE=banana" 这类笔误静默按默认走）
    logger.warning("%s=%r 无法识别为布尔值，回落默认 %s", name, raw, default)
    return default


def single_max() -> int:
    """每段目标长度（切分粒度）。"""
    return _env_int("AGENT_REPLY_SINGLE_MAX", DEFAULT_SINGLE_MAX, minimum=100)


def merge_segments() -> int:
    """段数**超过**该值才合并转发；不超过则逐条发送（人不会一句话刷满屏）。"""
    return _env_int("AGENT_REPLY_MERGE_SEGMENTS", DEFAULT_MERGE_SEGMENTS, minimum=1)


def forward_max() -> int:
    """发文件阈值：总字数超过它就**直接发 md 文件**（不再发文本或卡片）。

    保证不小于单条阈值，否则分层语义自相矛盾。
    """
    value = _env_int("AGENT_REPLY_FORWARD_MAX", DEFAULT_FORWARD_MAX, minimum=100)
    return max(value, single_max())


def max_nodes() -> int:
    return _env_int("AGENT_REPLY_FORWARD_MAX_NODES", DEFAULT_MAX_NODES, minimum=1)


def forward_enabled() -> bool:
    return _env_bool("AGENT_REPLY_FORWARD", True)


def file_in_group_enabled() -> bool:
    """群聊超长回复是否允许改发**群文件**（默认允许，保持既有分层行为）。

    M7 取舍：群文件会长期留在群文件列表里（不随消息撤回、后入群成员也能下载），
    且部分群只有管理员能上传——在意这两点就把 ``AGENT_REPLY_FILE_IN_GROUP=0``，
    超长回复会回落成合并转发卡片（仍是一条消息，不刷屏）。
    """
    return _env_bool("AGENT_REPLY_FILE_IN_GROUP", True)


def table_to_image_enabled() -> bool:
    """回复中的 MD 表格是否渲染成图片发送（默认开启）。

    QQ 聊天框不渲染 Markdown：表格以纯文本发出时竖线错位、观感极差
    （实测：对比类回答整段不可读）。渲染失败（无中文字体等）时自动降级
    为原文本，宁可文本错位也不发"豆腐块"图片。
    """
    return _env_bool("AGENT_TABLE_TO_IMAGE", True)


def bot_nickname() -> str:
    """合并转发节点的显示名（必须用 bot 自己的身份，伪造他人是明确的风控点）。"""
    return identity.bot_display_name()


# ---------------------------------------------------------------------------
# 消息切分（原 matcher._split_qq_message，行为不变）
# ---------------------------------------------------------------------------
def _split_on_blank_lines(text: str) -> list[str]:
    """按空行预切分为语义段（空行 = 一条消息该断的地方）。

    ``` 围栏内的空行**不是**边界——代码块内的空行切开会把一段代码拦腰拆成
    两条消息，破坏可复制性。围栏行本身（``` / ```python）跟随所属段。
    """
    parts: list[str] = []
    buf: list[str] = []
    in_fence = False
    for line in text.split("\n"):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            buf.append(line)
            continue
        if not in_fence and not line.strip():
            parts.append("\n".join(buf))
            buf = []
            continue
        buf.append(line)
    parts.append("\n".join(buf))
    return parts


def split_message(text: str, max_len: int = DEFAULT_SINGLE_MAX) -> list[str]:
    """按句边界切分，避免在词/代码/URL 中间断开。

    **空行 = 语义边界**：空行分隔的短段各自独立成条，**不跨段拼装**——
    LLM 按语义写成多条短消息时，发送侧就逐条发（像真人连发），
    而不是把两段 40 字的话拼成一条 80 字的大块。单段超过 ``max_len``
    仍走句边界贪心 + 硬切（保持长文可读）。

    **保留行内空白**：只在边界处断开，不逐行 strip——否则长回复里的代码块缩进与空行
    会被压平（评审发现：``def f(x):`` + 缩进的 ``if x:`` 会被压成顶格）。
    只裁掉每个分块**首尾**的空白。
    """
    if not text:
        return []
    paras = [p for p in (pp.strip() for pp in _split_on_blank_lines(text)) if p]
    if len(paras) <= 1 and len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    for para in paras:
        if len(para) <= max_len:
            chunks.append(para)
            continue
        chunks.extend(_split_long_paragraph(para, max_len))
    return [c for c in chunks if c]


def _split_long_paragraph(text: str, max_len: int) -> list[str]:
    """单个超长语义段的切分：句边界贪心装填 + 超长段硬切（原 split_message 主体）。"""
    # 边界字符留在前一段、且不吞掉后续空白：'a\\n    b' -> ['a\\n', '    b']
    segments = re.split(r"(?<=[。！？；\n])", text)

    chunks: list[str] = []
    buf = ""

    for seg in segments:
        if not seg:
            continue
        if len(buf) + len(seg) <= max_len:
            buf += seg
            continue
        if buf:
            chunks.append(buf.strip())
            buf = ""
        if len(seg) <= max_len:
            buf = seg
            continue
        # 超长段落硬切：优先换行、空格、中文标点边界，避免切断词/代码
        start = 0
        while start < len(seg):
            end = min(start + max_len, len(seg))
            if end < len(seg):
                cut = seg.rfind("\n", start, end)
                if cut == -1 or cut <= start:
                    cut = seg.rfind(" ", start, end)
                if cut == -1 or cut <= start:
                    for p in "。，；、！？：":
                        cut = seg.rfind(p, start, end)
                        if cut > start:
                            cut += 1
                            break
                if cut == -1 or cut <= start:
                    cut = end
            else:
                cut = end
            chunks.append(seg[start:cut].strip())
            start = cut
        buf = ""

    if buf:
        chunks.append(buf.strip())
    # 过滤空白块（纯空格/仅符号被剥掉后可能为空）
    return [c for c in chunks if c]


# ---------------------------------------------------------------------------
# 节流
# ---------------------------------------------------------------------------
class _Bucket:
    """单个维度的发送记录：最近一次时间 + 窗口内的发送时间。"""

    __slots__ = ("last", "history")

    def __init__(self) -> None:
        self.last: float | None = None
        self.history: deque[float] = deque()

    def prune(self, now: float, window: float) -> None:
        while self.history and now - self.history[0] >= window:
            self.history.popleft()

    def interval_wait(self, now: float, min_interval: float) -> float:
        """最小间隔分量：**硬约束**，不参与软上限。"""
        if self.last is not None and now - self.last < min_interval:
            return min_interval - (now - self.last)
        return 0.0

    def window_wait(self, now: float, per_window: int, window: float) -> float:
        """每窗口条数分量：**软约束**，超出时最多再等 max_wait 就放行。"""
        self.prune(now, window)
        if per_window > 0 and len(self.history) >= per_window:
            return window - (now - self.history[0])
        return 0.0

    def record(self, now: float) -> None:
        self.history.append(now)
        self.last = now


# acquire 的迭代上界：正常时钟下一两次就够；注入时钟（sleep 不推进时间）时靠它兜底，
# 否则会出现「残差被浮点吸收 → 永远差一点点 → 死循环」（评审已复现）。
_MAX_ACQUIRE_ITER = 32
_EPS = 1e-6


class OutboundThrottle:
    """出站节流：per-target 最小间隔 + 每窗口条数上限 + 全局（账号级）最小间隔。

    两个分量的性质不同（这是第一版写错的地方）：

    - **最小间隔（per-target + 全局）是硬约束**，任何情况下都完整执行。第一版把
      「最小间隔」和「窗口条数」合并成一个 wait，再对合并值套软上限，结果一旦越过
      窗口上限就**连最小间隔一起失效**——默认配置下同一会话可瞬时放行 21 条，
      正好与该模块「防风控」的目标相反。
    - **窗口条数上限是软约束**：需要等待超过剩余 ``max_wait`` 时，最多再等
      ``max_wait`` 就放行并告警，避免提醒/回复被无限期卡住。

    注意 ``max_wait`` 只约束窗口分量，不约束最小间隔：若把它配得比
    ``min_interval`` 还小，最小间隔仍然会被完整执行（``default_throttle`` 会告警）。
    另外它也不约束**排队**：同一 target 并发 N 次发送时，最后一个的总阻塞可达
    (N-1) × 单次持锁时间。
    """

    def __init__(
        self,
        *,
        min_interval: float = DEFAULT_MIN_INTERVAL,
        per_window: int = DEFAULT_PER_WINDOW,
        window: float = DEFAULT_WINDOW,
        global_min_interval: float = DEFAULT_GLOBAL_MIN_INTERVAL,
        max_wait: float = DEFAULT_MAX_WAIT,
        max_targets: int = DEFAULT_MAX_TARGETS,
        clock=time.monotonic,
        sleep=asyncio.sleep,
    ) -> None:
        self.min_interval = min_interval
        self.per_window = per_window
        self.window = window
        self.global_min_interval = global_min_interval
        self.max_wait = max_wait
        self.max_targets = max_targets
        self._clock = clock
        self._sleep = sleep
        self._locks: dict[str, asyncio.Lock] = {}
        self._targets: dict[str, _Bucket] = {}
        self._global = _Bucket()
        self._last_seen = 0.0

    def _now(self) -> float:
        """读时钟并做单调钳制：时钟回拨会让窗口永远滚不过去、history 无界增长。"""
        now = self._clock()
        if now < self._last_seen:
            now = self._last_seen
        self._last_seen = now
        return now

    def _bucket(self, target: str) -> _Bucket:
        bucket = self._targets.get(target)
        if bucket is None:
            bucket = self._targets[target] = _Bucket()
        return bucket

    def _waits(self, target: str, now: float) -> tuple[float, float]:
        """返回 (最小间隔分量, 窗口条数分量)；都基于同一个 now。

        只读：不会为没见过的 target 建桶（``wait_for`` 因此没有副作用）。
        """
        wait_min = self._global.interval_wait(now, self.global_min_interval)
        wait_win = 0.0
        bucket = self._targets.get(target)
        if bucket is not None:
            wait_min = max(wait_min, bucket.interval_wait(now, self.min_interval))
            wait_win = bucket.window_wait(now, self.per_window, self.window)
        return wait_min, wait_win

    def wait_for(self, target: str) -> float:
        """当前还需要等多久（硬间隔与窗口分量取大者，不套软上限）。

        只读、不记账、不建桶，供测试与观测。
        """
        now = self._now()
        wait_min, wait_win = self._waits(target, now)
        return max(wait_min, wait_win)

    async def acquire(self, target: str) -> float:
        """取到一次发送额度，返回**本次自身**等待秒数（不含排队时间）。

        同 target 串行（FIFO，无饥饿），跨 target 只受全局约束。
        """
        lock = self._locks.get(target)
        if lock is None:
            lock = self._locks[target] = asyncio.Lock()
        async with lock:
            waited = 0.0
            for _ in range(_MAX_ACQUIRE_ITER):
                now = self._now()
                wait_min, wait_win = self._waits(target, now)
                # 最小间隔全量执行；窗口分量最多再等 max_wait 的余额
                grace = max(self.max_wait - waited, 0.0)
                wait = max(wait_min, min(wait_win, grace))
                if wait <= _EPS:
                    if waited >= self.max_wait:
                        # M（REVIEW-6745556..d730827）：等满软上限才走到这里——
                        # 排查「这条为什么发慢了」的可见信号；正常路径（无需等待）
                        # waited=0 不打日志。32 轮迭代耗尽的极端路径另有告警。
                        logger.warning(
                            "出站节流：%s 等待 %.1fs 后放行（超过 max_wait=%.1fs 软上限）",
                            target,
                            waited,
                            self.max_wait,
                        )
                    self._record(target, now)
                    return waited
                await self._sleep(wait)
                waited += wait
            logger.warning(
                "出站节流：%s 在 %d 轮内仍未满足间隔（注入时钟或极端参数？），放行并告警",
                target,
                _MAX_ACQUIRE_ITER,
            )
            self._record(target, self._now())
            return waited

    def _record(self, target: str, now: float) -> None:
        self._global.record(now)
        self._bucket(target).record(now)
        self._evict_idle()

    def _evict_idle(self) -> None:
        """限制 target 表大小：长期运行的机器人可能见过 1e5 个会话，不清理会缓慢泄漏。

        只淘汰当前没有被持锁的桶；被淘汰的桶会丢掉自己的窗口记录，属于有界性换精度的
        取舍（默认上限 4096 个会话，远大于同时活跃量）。
        """
        if self.max_targets <= 0 or len(self._targets) <= self.max_targets:
            return
        overflow = len(self._targets) - self.max_targets
        for target in list(self._targets.keys()):
            if overflow <= 0:
                return
            lock = self._locks.get(target)
            if lock is not None and lock.locked():
                continue
            self._targets.pop(target, None)
            self._locks.pop(target, None)
            overflow -= 1

    def reset(self) -> None:
        self._locks.clear()
        self._targets.clear()
        self._global = _Bucket()


_default_throttle: OutboundThrottle | None = None


def default_throttle() -> OutboundThrottle:
    """进程级共享实例：回复与主动推送共用同一份额度，避免两边各自计数。"""
    global _default_throttle
    if _default_throttle is None:
        _default_throttle = OutboundThrottle(
            min_interval=_env_float(
                "AGENT_OUTBOUND_MIN_INTERVAL", DEFAULT_MIN_INTERVAL
            ),
            per_window=_env_int("AGENT_OUTBOUND_PER_MIN", DEFAULT_PER_WINDOW),
            global_min_interval=_env_float(
                "AGENT_OUTBOUND_GLOBAL_MIN_INTERVAL", DEFAULT_GLOBAL_MIN_INTERVAL
            ),
            max_wait=_env_float(
                "AGENT_OUTBOUND_MAX_WAIT", DEFAULT_MAX_WAIT, minimum=0.0
            ),
            max_targets=_env_int(
                "AGENT_OUTBOUND_MAX_TARGETS", DEFAULT_MAX_TARGETS, minimum=0
            ),
        )
        th = _default_throttle
        if th.max_wait and th.max_wait < max(th.min_interval, th.global_min_interval):
            logger.warning(
                "AGENT_OUTBOUND_MAX_WAIT=%.1fs 小于最小间隔（per-target %.1fs / 全局 %.1fs）："
                "软上限只约束「窗口条数」分量，最小间隔仍会完整执行",
                th.max_wait,
                th.min_interval,
                th.global_min_interval,
            )
    return _default_throttle


# ---------------------------------------------------------------------------
# 发送
# ---------------------------------------------------------------------------
def _is_uncertain_failure(err: BaseException) -> bool:
    """异常是否**无法判断请求有没有送达**（超时/连接断开）。

    判据由 :func:`agentcore.skills.file_sender.is_uncertain_send_error` 唯一实现，
    这里只转发，避免文件发送与合并转发两处规则各自漂移。
    """
    from agentcore.skills.file_sender import is_uncertain_send_error

    return is_uncertain_send_error(err)


def _resolve_throttle(throttle: OutboundThrottle | None) -> OutboundThrottle:
    return throttle if throttle is not None else default_throttle()


async def _send_text(
    bot,
    kind: str,
    ident: int,
    text: str,
    throttle: OutboundThrottle | None = None,
) -> None:
    await _resolve_throttle(throttle).acquire(f"{kind}:{ident}")
    if kind == "group":
        await bot.send_group_msg(group_id=ident, message=text)
    else:
        await bot.send_private_msg(user_id=ident, message=text)


async def _send_image(
    bot,
    kind: str,
    ident: int,
    png: bytes,
    throttle: OutboundThrottle | None = None,
    *,
    mode: str = MODE_TABLE_IMAGE,
) -> None:
    """以 base64:// 图片消息发送（过与文本同一进程级节流）。"""
    if MessageSegment is None:  # pragma: no cover - 依赖缺失
        raise RuntimeError("MessageSegment unavailable")
    await _resolve_throttle(throttle).acquire(f"{kind}:{ident}")
    seg = MessageSegment.image(f"base64://{base64.b64encode(png).decode('ascii')}")
    if kind == "group":
        await bot.send_group_msg(group_id=ident, message=seg)
    else:
        await bot.send_private_msg(user_id=ident, message=seg)
    logger.info(
        "[reply] %s:%s | mode=%s | %d bytes",
        kind,
        ident,
        mode,
        len(png),
    )


async def _try_forward(
    bot,
    kind: str,
    ident: int,
    chunks: list[str],
    self_id: str,
    nickname: str,
    throttle: OutboundThrottle | None = None,
) -> str:
    """尝试合并转发，返回 ``FORWARD_OK`` / ``FORWARD_FAILED`` / ``FORWARD_UNCERTAIN``。

    **只有「确定没发出去」才允许降级重发**。超时/连接断开这类异常无法判断请求是否
    已经抵达实现（评审实测：把异常当成"没发出去"会导致同一份卡片发两次），此时返回
    ``FORWARD_UNCERTAIN``，由调用方放弃投递而不是重复发送。
    """
    if MessageSegment is None:  # pragma: no cover - 依赖缺失
        logger.warning("合并转发不可用：MessageSegment 未导入，降级逐条发送")
        return FORWARD_FAILED
    uid_text = str(self_id or "").strip()
    if not uid_text.isdigit():
        # node 必须标 bot 自己的 QQ；拿不到就退回逐条，避免伪造他人身份（风控点）
        logger.warning("合并转发缺少合法的 self_id（%r），降级逐条发送", self_id)
        return FORWARD_FAILED

    nodes = [
        MessageSegment.node_custom(user_id=int(uid_text), nickname=nickname, content=c)
        for c in chunks
    ]
    if kind == "group":
        attempts: list[tuple[str, dict]] = [
            ("send_group_forward_msg", {"group_id": ident, "messages": nodes}),
            # go-cqhttp 风格的统一接口（带 message_type）。注意：这条只在第一个 API
            # 抛错后才会用到，且字段形状未经真机验证——若你的实现两者都不认，
            # 会直接降级为逐条发送（见 README「长回复投递」）。
            (
                "send_forward_msg",
                {"message_type": "group", "group_id": ident, "messages": nodes},
            ),
        ]
    else:
        attempts = [
            ("send_private_forward_msg", {"user_id": ident, "messages": nodes}),
            (
                "send_forward_msg",
                {"message_type": "private", "user_id": ident, "messages": nodes},
            ),
        ]

    throttle_obj = _resolve_throttle(throttle)
    # 额度按「一次逻辑投递」取一次：备用 API 只是同一份消息的另一种发法，
    # 若每次尝试都取额度，转发不被支持时每条长回复会白吃 2 份额度与 2 个最小间隔。
    await throttle_obj.acquire(f"{kind}:{ident}")
    for api, params in attempts:
        try:
            await bot.call_api(api, **params)
            logger.info(
                "合并转发成功：%s api=%s nodes=%d", f"{kind}:{ident}", api, len(nodes)
            )
            return FORWARD_OK
        except Exception as e:
            if _is_uncertain_failure(e):
                logger.error(
                    "合并转发结果未确认：%s api=%s err=%s —— 可能已送达，不再重发（避免重复）",
                    f"{kind}:{ident}",
                    api,
                    e,
                )
                return FORWARD_UNCERTAIN
            logger.warning(
                "合并转发失败：%s api=%s err=%s，尝试下一方案",
                f"{kind}:{ident}",
                api,
                e,
            )
    return FORWARD_FAILED


async def _send_file(
    bot,
    kind: str,
    ident: int,
    text: str,
    *,
    throttle: OutboundThrottle | None = None,
) -> str:
    """把长回复作为 md 文件发送，返回三态 ``FORWARD_OK/FAILED/UNCERTAIN``。

    - **私聊**：走 ``agentcore.skills.file_sender``（协议端 HTTP 优先，退化为 base64://）
    - **群聊**：走 OneBot ``upload_group_file``（``base64://`` 承载，免落盘）

    文件和文本一样要走节流；并且必须用**触发本次回复的 bot**，否则多账号部署时
    正文和附件会来自不同账号。

    M6：只有 ``FAILED``（确定没发出去）才允许调用方降级重发；``UNCERTAIN``
    （超时/断连，请求可能已经送达）必须直接放弃——否则同一内容会到用户手里两遍。
    """
    filename = "reply.md"
    await _resolve_throttle(throttle).acquire(f"{kind}:{ident}")
    if kind == "group":
        try:
            encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
            await bot.upload_group_file(
                group_id=int(ident), file=f"base64://{encoded}", name=filename
            )
            logger.info(
                "长回复以群文件发送：%s (%d 字符)", f"{kind}:{ident}", len(text)
            )
            return FORWARD_OK
        except Exception as e:
            if _is_uncertain_failure(e):
                logger.error(
                    "群文件结果未确认：group=%s err=%s —— 可能已上传，不再降级重发（避免重复）",
                    ident,
                    e,
                )
                return FORWARD_UNCERTAIN
            logger.warning(
                "群文件发送失败，降级为文本投递：group=%s", ident, exc_info=True
            )
            return FORWARD_FAILED
    try:
        from agentcore.skills.file_sender import (
            FILE_SEND_OK_PREFIX,
            FILE_SEND_UNCERTAIN_PREFIX,
            send_markdown_file,
        )

        result = await send_markdown_file(str(ident), text, filename=filename, bot=bot)
        if str(result).startswith(FILE_SEND_OK_PREFIX):
            return FORWARD_OK
        if str(result).startswith(FILE_SEND_UNCERTAIN_PREFIX):
            # 私聊路径内部把超时压成了不确定标记（见 file_sender）；同样不得重发
            logger.error(
                "私聊文件结果未确认：user=%s result=%s —— 不再降级重发（避免重复）",
                ident,
                result,
            )
            return FORWARD_UNCERTAIN
        logger.warning("长回复发文件未成功：%s", result)
    except Exception as e:
        if _is_uncertain_failure(e):
            logger.error(
                "长回复发文件结果未确认：user=%s err=%s —— 不再重发（避免重复）",
                ident,
                e,
            )
            return FORWARD_UNCERTAIN
        logger.exception("长回复发文件异常")
    return FORWARD_FAILED


def _repack_chunks(chunks: list[str], limit: int) -> list[str]:
    """把 chunks 均匀合并到至多 ``limit`` 段，保证「最多 limit 条消息」（M4）。

    为什么需要：``split_message`` 的贪心装填遇到 > ``SINGLE_MAX`` 的长段会先 flush
    再硬切，段数可达 ``ceil(len/SINGLE_MAX)`` 的 ~2.9 倍。默认配置（SINGLE=100、
    NODES=30）下 **1456 字**实测切出 **42 段** → 段数超过节点上限 → 回落逐条 42 条连发，
    正是分层机制要消灭的刷屏场景。

    合并只做拼接，不丢字符也不重排；单条因此可能长于 ``SINGLE_MAX``（它只是切分目标，
    不是硬上限），但**条数**被节点上限兜住。
    """
    if limit <= 0 or len(chunks) <= limit:
        return chunks
    total = len(chunks)
    out: list[str] = []
    for index in range(limit):
        lo = index * total // limit
        hi = (index + 1) * total // limit
        # 空行预切分已去掉段间分隔符；重打包必须补回换行，否则段落/列表项粘连。
        merged = "\n".join(chunks[lo:hi])
        if merged:
            out.append(merged)
    return out or chunks


def _is_semantic_burst(text: str, chunks: list[str], max_len: int) -> bool:
    """chunks 是否恰好是「空行分隔的语义短段、逐段独立、无硬切」。

    判定 = chunks 与空行预切分的段列表完全一致，且每段都在 SINGLE_MAX 内。
    技术长文（段被硬切成多块）不满足一致性，仍按 merge_segments 走卡片。
    """
    if len(chunks) > DEFAULT_SHORT_BURST_SEGMENTS:
        return False
    paras = [p.strip() for p in _split_on_blank_lines(text) if p.strip()]
    if len(paras) != len(chunks):
        return False
    return all(a == b for a, b in zip(chunks, paras, strict=True)) and all(
        len(c) <= max_len for c in chunks
    )


async def deliver_reply(
    bot,
    *,
    kind: str,
    ident: int,
    text: str,
    self_id: str = "",
    nickname: str = "",
    throttle: OutboundThrottle | None = None,
) -> str:
    """按「长度分层」投递一条回复，返回实际使用的模式。

    分层（默认阈值，均可用 env 覆盖）：

    - 总字数 ``> AGENT_REPLY_FORWARD_MAX``（默认 1500）→ **直接发 md 文件**
      （长内容发文件比刷屏或超大卡片更合适；私聊走 file_sender，群聊走 upload_group_file。
      发文件**确定失败**才降级到下面的文本路径，不让用户什么都收不到）
    - 段数 ``<= AGENT_REPLY_MERGE_SEGMENTS``（默认 3）→ **逐条发送**（每段约 SINGLE_MAX 字）
    - **纯语义短段例外**：空行分隔、无硬切且段数 ``<= 6`` → 仍逐条发送（固定上限，非 env）
    - 非纯语义短段且段数 ``> AGENT_REPLY_MERGE_SEGMENTS``、``<= AGENT_REPLY_FORWARD_MAX_NODES`` → **合并转发成一张卡片**
    - 段数 ``> 节点上限`` → 先**重打包**到至多节点上限段（M4），再按上面两条走，
      因此一条回复最多产生 ``节点上限`` 条消息，不会退化成几十条连发

    模式：``file`` / ``single`` / ``chunked`` / ``forward`` / ``forward-unconfirmed`` /
    ``file-unconfirmed`` / ``table-image``（后两者表示投递结果未知，**刻意不重发**以免同内容两遍）。
    """
    text = text or ""

    # 0) MD 表格 → 图片：QQ 不渲染 Markdown，表格纯文本发出竖线错位（实测观感极差）。
    #    先发图片，剩余文本继续走下面的分层；渲染失败时表格拼回文本（顺序会变，
    #    但降级路径保证内容不丢——宁可文本错位也不发无字体的豆腐块图）。
    if table_to_image_enabled():
        tables, rest = split_tables(text)
        if tables:
            text = rest
            for tbl in tables[:DEFAULT_MAX_TABLES_PER_REPLY]:
                try:
                    # 评审 H-1：render 是同步 CPU（Pillow），必须卸载到线程——
                    # 否则最坏表格（30×50 全中文实测 7.3s）冻结整个事件循环
                    png = await asyncio.to_thread(render_table_png, tbl)
                except Exception:
                    # 评审 M-1/L-1：渲染异常等同降级（拼回文本），不冒泡——
                    # 否则整条回复被"出错啦"替换、剩余文本与后续表格全丢
                    logger.exception("表格渲染异常，降级为纯文本：%r", tbl[:40])
                    png = None
                if png is None:
                    text = f"{text}\n\n{tbl}".strip() if text else tbl
                    continue
                try:
                    await _send_image(bot, kind, ident, png, throttle)
                except Exception:
                    # 发送失败不拼回（可能已送达），记日志继续剩余投递
                    logger.exception("表格图片发送失败，继续剩余投递")
            # 超出每回复表数上限的表格降级纯文本（评审 M-1：N 张表渲染耗时 N 倍）
            for tbl in tables[DEFAULT_MAX_TABLES_PER_REPLY:]:
                text = f"{text}\n\n{tbl}".strip() if text else tbl
                logger.info(
                    "表格数超过上限 %d，降级为纯文本", DEFAULT_MAX_TABLES_PER_REPLY
                )
            if not text.strip():
                return MODE_TABLE_IMAGE

    # 1) 超长：直接发文件（失败则继续走文本分层，至少不静默丢消息）
    if len(text) > forward_max():
        if kind == "group" and not file_in_group_enabled():
            # M7：群文件长期留存（不随消息撤回），给运维一个关掉它的开关
            logger.info(
                "群聊已关闭长回复发文件（AGENT_REPLY_FILE_IN_GROUP=0），改走文本分层：group=%s 字符数=%d",
                ident,
                len(text),
            )
        else:
            status = await _send_file(bot, kind, ident, text, throttle=throttle)
            if status == FORWARD_OK:
                return MODE_FILE
            if status == FORWARD_UNCERTAIN:
                # M6：文件很可能已经发出去了，再降级发一遍全文就是同一内容两遍
                return MODE_FILE_UNCONFIRMED
            logger.warning("长回复发文件失败，降级为文本投递：%s:%s", kind, ident)

    chunks = split_message(text, single_max())
    # 2) M4：段数超过节点上限时先重打包，否则下面的转发条件不成立、会逐条刷屏
    if len(chunks) > max_nodes():
        before = len(chunks)
        chunks = _repack_chunks(chunks, max_nodes())
        logger.warning(
            "长回复段数 %d 超过节点上限 %d，已重打包为 %d 段（避免逐条刷屏）；"
            "若希望保持短消息，可把 AGENT_REPLY_FORWARD_MAX 调小到 <= %d 字，"
            "或提高 AGENT_REPLY_FORWARD_MAX_NODES",
            before,
            max_nodes(),
            len(chunks),
            single_max() * max_nodes(),
        )
    if len(chunks) <= 1:
        await _send_text(
            bot, kind, ident, chunks[0] if chunks else "（回复内容为空）", throttle
        )
        return MODE_SINGLE

    mode = ""
    # 2) 段数超过阈值才合并；否则逐条（≤3 条，阅读上更像真人连续发言）。
    #    例外：chunks 与空行预切分的语义段完全一致（= LLM 有意按空行写成的多条短消息，
    #    没有任何段被硬切）时，上限放宽到 SHORT_BURST_SEGMENTS——真人本来就会连发
    #    五六条短消息，第 4 条就折叠成卡片反而把「逐条发」的语义切断了。
    burst_limit = merge_segments()
    if _is_semantic_burst(text, chunks, single_max()):
        burst_limit = max(burst_limit, DEFAULT_SHORT_BURST_SEGMENTS)
    if forward_enabled() and len(chunks) > burst_limit and len(chunks) <= max_nodes():
        status = await _try_forward(
            bot, kind, ident, chunks, self_id, nickname or bot_nickname(), throttle
        )
        if status == FORWARD_OK:
            mode = MODE_FORWARD
        elif status == FORWARD_UNCERTAIN:
            # 可能已送达：再发一遍就是重复刷屏，宁可不发（有 ERROR 日志可查）
            return MODE_UNCONFIRMED
    if not mode:
        logger.info("逐条发送：%s chunks=%d", f"{kind}:{ident}", len(chunks))
        failed = 0
        for index, chunk in enumerate(chunks, 1):
            try:
                await _send_text(bot, kind, ident, chunk, throttle)
            except Exception:
                # 单块失败不中断：否则后面所有分块都被丢掉，用户只看到一条报错
                failed += 1
                logger.exception(
                    "逐条发送失败：%s 第 %d/%d 块",
                    f"{kind}:{ident}",
                    index,
                    len(chunks),
                )
        if failed == len(chunks):
            raise RuntimeError(f"逐条发送全部失败（{failed} 块）")
        if failed:
            logger.warning(
                # F5：给日志一个稳定可 grep 的前缀（[reply] 行的 mode=chunked
                # 与全成功无法区分，部分失败时操作侧要能一键捞出这批）
                "[reply-partial] 长回复有 %d/%d 块发送失败：%s",
                failed,
                len(chunks),
                f"{kind}:{ident}",
            )
        mode = MODE_CHUNKED
    return mode
