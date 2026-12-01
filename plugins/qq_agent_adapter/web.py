"""Web 总览：在浏览器里看运行状态 + 受控写入面。

安全模型——这是本仓新增的攻击面，写错等于把 bot 数据暴露全网：

1. **fail-closed**：未配置 ``AGENT_WEB_TOKEN`` 时**整个 web 面不挂载**。
   默认部署（照抄 .env.example 但没设 token） therefore 没有任何暴露。
2. **登录换会话**：原始 token 只能调 ``POST /api/login``——token（Bearer 头）
   + TOTP 码（写面开启时）双要素换取服务端记账的会话凭证（默认 12h，
   ``AGENT_WEB_SESSION_TTL_MIN`` 可调）。数据面（读+写）只认会话凭证，
   token 直连一律 401——否则 2FA 就被绕过了。会话放 sessionStorage
   （标签页内存，关闭即失效）+ Bearer 头传输，不进 URL。
   只读部署（未开 ``AGENT_WEB_WRITE``）维持纯 token 登录（2FA 的动机是
   保护写面，不给只读部署平添取码负担）。
3. token/会话均从 ``Authorization: Bearer`` 取，恒等比较；**不接受 URL
   query**（query 会进反代/访问日志）。备份下载是唯一例外：POST 确认后以
   一次性 HttpOnly cookie 下发票据（单次 / 90s / 绑定文件名与来源 IP），
   浏览器原生 GET 用它取文件，票据不进 URL。
4. 可选 ``AGENT_WEB_ALLOW_CIDRS`` 源 IP 白名单（直连场景；登录同样受其
   约束）。反代部署下 ``request.client.host`` 是反代地址，那种场景应在
   反代层做 IP 限制。
5. 路由统一挂在 ``/agent-web`` 前缀，避开 OneBot 反向 WS 的路径。
6. **写入**：仅 ``AGENT_WEB_ALLOW_CIDRS`` 已配置 **且** ``AGENT_WEB_WRITE=1``
   时挂载（更严的 fail-closed）。写操作不再逐个收 2FA（2026-10-31 管理员
   定夺前移到登录），但仍保留两段确认：challenge（HMAC 绑定 nonce|key|
   新值|时间戳，5 分钟时效）保证"确认框展示的值 = 实际写入的值"，nonce
   单次消费防重放。每次写入有审计（``diagnostics.record``）与改前备份。
   登录的 TOTP 失败按源 IP 限速（15 分钟 5 次锁定）——6 位码的在线爆破面。

数据口径：所有数字都来自现成来源（``budget`` 账本、``kb.stats()``、
``LLMClient.model_status()``、``driver._agent_*``），取不到就置 null 并在
``errors`` 里说明原因——**不猜、不补零**（恒真数据比没有更糟）。
设置视图（``/api/settings``）额外口径：只展示白名单键、标注生效时机
（即时 / 需重启）、``base_url`` 与 api_key 不进响应体。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import time
from pathlib import Path
from typing import Any

from agentcore.boolenv import env_bool, env_flag
from agentcore.diagnostics import recent as _recent_events
from agentcore.personas.backup import (
    atomic_copy_0600 as _atomic_copy_0600,
)
from agentcore.personas.backup import (
    persona_backup_path as _persona_backup_path,
)
from agentcore.personas.backup import (
    prune_persona_backups as _prune_persona_backups,
)
from plugins.qq_agent_adapter import config_write as cw
from plugins.qq_agent_adapter import cron_web

logger = logging.getLogger(__name__)

# 必须**模块级**导入：本文件有 `from __future__ import annotations`，注解是惰性
# 字符串，FastAPI 靠模块全局解析它们——若在函数内 import，`request: Request`
# 会被当成 query 参数（实测 422 missing query request）。非 fastapi driver 的
# 部署下降级为 None，mount_web 直接不挂载。
try:
    from fastapi import Depends, FastAPI, HTTPException, Query, Request
    from fastapi.responses import (
        FileResponse,
        HTMLResponse,
        JSONResponse,
    )
except Exception:  # pragma: no cover - 没有 fastapi 的部署
    Depends = FastAPI = HTTPException = Query = Request = None  # type: ignore[assignment]
    FileResponse = HTMLResponse = JSONResponse = None  # type: ignore[assignment]

PREFIX = "/agent-web"
# 群统计只读面：每个群展示的词数上限（榜单条数走 groupstats.top_n()）
_GROUP_STATS_WORDS = 30

# 历史累计要遍历所有月份账本，不该跟着 5s 轮询反复算
_HISTORY_TTL = 60.0
_history_cache: dict[str, Any] = {"at": 0.0, "value": None}

# ---------- 受控写入（D2-1）+ 登录会话 ----------
# 门禁定稿（BACKLOG D 组）：AGENT_WEB_ALLOW_CIDRS 已配置 **且** AGENT_WEB_WRITE=1，
# 缺一写路由整体不挂载（比读面更严的 fail-closed）。
#
# 2026-10-31 起 2FA 从「每个写操作」挪到「登录」（管理员定夺：每次更新都要私聊
# bot 取码太麻烦）。登录 = web token + TOTP（写面开启时）→ 服务端记账的会话
# 凭证；会话有效期内读写都不再要 2FA。安全性质不弱化的关键在：**原始 web token
# 只能调 /api/login**，不能直接访问任何数据面——否则等于绕过 2FA。会话泄漏 =
# 有效期内可写，以短 TTL（默认 12h）+ sessionStorage（标签页内存）收敛。
_WRITE_WINDOW = 300
_write_lock = asyncio.Lock()
# 会话表：sid → {"at": 签发时间, "ip": 来源}。进程内记账（单进程 asyncio，
# 无跨实例共享需求）；过期懒清理（登录/校验时顺手扫）。不绑 IP：移动网络
# IP 跳变会频繁踢登录，2FA 已是登录时的独立第二因素。
_sessions: dict[str, dict[str, Any]] = {}
_SESSION_TTL_DEFAULT_MIN = 720  # 12 小时：一个工作日内免重复取码
_SESSION_TTL_MIN_MIN = 5
_ttl_warned = False
# 登录处同源 IP 的 TOTP 失败时间戳序列（REVIEW-1b16fa7..9c2d3c1 H4 的爆破面
# 从写路径平移到登录路径：持 token 者可无限换 6 位 TOTP 码在线爆破——±1 窗 =
# 3 个有效码/10⁶。15 分钟内 5 次失败即锁）。
_LOGIN_FAIL_LIMIT = 5
_LOGIN_FAIL_WINDOW_S = 900
_login_fails: dict[str, list[int]] = {}
# 已记过「locked」取证事件的 IP（首次进入锁定态记一次；成功登录/键过期时清除
# ——线3-L2：锁定态的后续尝试静默 429，不逐笔刷 recent 面板）
_login_lock_notified: set[str] = set()
# nonce → 首次命中的时间。判重必须按 **nonce** 记账：原先按 (nonce, 当前窗口)
# 记账，跨窗口边界时同一码的第二次消费会落到新键上被放行（REVIEW
# 26fec4d..3ce6e0a 的 M1，时钟推进复现实锤）。
_used_confirms: dict[str, int] = {}


def _session_ttl_s() -> float:
    """AGENT_WEB_SESSION_TTL_MIN（分钟，缺省 720=12h，下限 5）。认不出的值
    告警一次后取默认（对齐 boolenv 的「不静默吞错值」纪律）。"""
    global _ttl_warned
    raw = (os.getenv("AGENT_WEB_SESSION_TTL_MIN") or "").strip()
    minutes: float = _SESSION_TTL_DEFAULT_MIN
    if raw:
        try:
            minutes = float(raw)
        except ValueError:
            if not _ttl_warned:
                logger.warning(
                    "AGENT_WEB_SESSION_TTL_MIN 非法值 %r，取默认 %d 分钟",
                    raw,
                    _SESSION_TTL_DEFAULT_MIN,
                )
                _ttl_warned = True
    return max(minutes, _SESSION_TTL_MIN_MIN) * 60


def _create_session(ip: str) -> tuple[str, int]:
    sid = secrets.token_urlsafe(32)
    now = time.time()
    ttl = _session_ttl_s()
    _sessions[sid] = {"at": now, "ip": ip}
    for stale in [k for k, v in _sessions.items() if now - v["at"] > ttl]:
        del _sessions[stale]
    return sid, int(ttl)


def _session_valid(supplied: str) -> bool:
    ent = _sessions.get(supplied)
    if ent is None:
        return False
    if time.time() - ent["at"] > _session_ttl_s():
        _sessions.pop(supplied, None)
        return False
    return True


def _write_enabled() -> bool:
    # L7（REVIEW-ee39c8e..e55cab5）：布尔 env 统一走 boolenv。旧写法只认字面
    # "1"，`AGENT_WEB_WRITE=true/yes/on` 会被静默判成关——运维以为开了写面、
    # 实际整个写路由没挂，而日志里一行记录都没有。认不出的值（如 `disabled`）
    # 告警一次后仍按**关**处理：这道门禁的方向不变，只是不再静默。
    return bool(_allow_cidrs()) and env_bool("AGENT_WEB_WRITE", False)


def _client_ip(request) -> str:
    return request.client.host if request.client else ""


def _env_value_or_none(key: str) -> str | None:
    """读 .env 某键当前值；文件缺失/读失败返回 None（展示层显示"未设置"）。

    挑战段与 preview 的旧值展示是**非关键路径**——文件层面的错误留给写入
    阶段（那里有 exists 预检 + env_file_missing），不在这两处裸 500。
    """
    try:
        return cw.parse_env_value(cw.read_env_text(cw.env_file_path()), key)
    except OSError:
        return None


def _confirm_token(nonce: str, key: str, file_text: str, ts: int | None = None) -> str:
    """写入 challenge：``f"{ts}:{HMAC}"``——HMAC(web_token, nonce|key|新值|ts)。

    绑定操作防篡改 + **时效**（无时效时一个 (nonce, token) 能无限换码重放）。
    ts 进 token 本体，验证端拆回，调用点无需多传参数；防篡改的意义在"确认框
    展示的值 = 实际写入的值"，2FA 门禁本身已由登录会话承担。
    """
    ts = int(time.time()) if ts is None else ts
    msg = f"{nonce}|{key}|{file_text}|{ts}".encode()
    digest = hmac.new(_web_token().encode(), msg, hashlib.sha256).hexdigest()[:32]
    return f"{ts}:{digest}"


def _consume_confirm(
    nonce: str,
    token: str,
    key: str,
    file_text: str,
) -> str | None:
    """校验并消费确认；返回错误原因，None = 通过。

    ① challenge（HMAC 绑定 nonce|key|值|时间戳，5 分钟时效）防篡改/换值/换键
    （确认框里看到的值与实际写入的值一致，防 XSS/代理层替换）；
    ② nonce 单次有效（防重放），10 分钟后清理过期记录防集合无界增长。
    TOTP 已挪到登录（_login）：写请求本身的门禁是会话凭证，而会话只能由
    token+2FA 换得。
    """
    if not (nonce.isascii() and token.isascii()):
        return "confirm_invalid_or_expired"
    ts_raw, _, digest = token.partition(":")
    if not ts_raw.isdigit() or abs(int(time.time()) - int(ts_raw)) > _WRITE_WINDOW:
        return "confirm_invalid_or_expired"
    if not hmac.compare_digest(
        token, _confirm_token(nonce, key, file_text, int(ts_raw))
    ):
        return "confirm_invalid_or_expired"
    if nonce in _used_confirms:
        return "confirm_reused"
    now = int(time.time())
    _used_confirms[nonce] = now
    for stale in [n for n, t in _used_confirms.items() if t < now - 600]:
        del _used_confirms[stale]
    return None


# ---------- 配置 ----------
def _web_token() -> str:
    return (os.getenv("AGENT_WEB_TOKEN") or "").strip()


def _allow_cidrs() -> list[str]:
    raw = (os.getenv("AGENT_WEB_ALLOW_CIDRS") or "").strip()
    return [c.strip() for c in raw.split(",") if c.strip()]


def _ip_allowed(host: str) -> bool:
    """未配置白名单 = 只靠 token；配置了则源 IP 必须在任一网段内。"""
    cidrs = _allow_cidrs()
    if not cidrs:
        return True
    if not host:
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    for c in cidrs:
        try:
            if addr in ipaddress.ip_network(c, strict=False):
                return True
        except ValueError:
            logger.warning("AGENT_WEB_ALLOW_CIDRS 含非法网段：%r", c)
    return False


# ---------- 待决定区（P4） ----------
# 面板只列最近 10 条悬空投递；完整账目由独立 uncertain 账本保留。
_PENDING_OUTBOX_MAX = 10
# 待处理一次性 job 最多列几条（jobs.json 手写，条数天然不多）
_PENDING_JOBS_MAX = 10


def _public_outbox_entry(e: dict) -> dict:
    """出站日志行的面板形态：只留字段（时间/目标/结果/原因/ref），**无正文**。

    ``detail`` 是调用方给的**原因类型**（超时/连接断开之类），不是消息内容；
    仍按 200 字截断后再出，与 ``agentcore/outbox.py`` 的 ``_DETAIL_MAX`` 同纪律。
    """
    return {
        "ts": float(e.get("ts") or 0),
        "target": str(e.get("target") or ""),
        "outcome": str(e.get("outcome") or ""),
        "ref": str(e.get("ref") or "")[:64],
        "detail": str(e.get("detail") or "")[:200],
    }


def _pending_decisions() -> dict:
    """待决定区（P4）：三类**需要人拍板**的悬空事项，总览面板据此提醒运维。

    为什么单独一块：这三件事的共同点是「发生了但没有结论」——
    ① 出站 ``uncertain``：发出去了、不知道到没到，铁律是绝不自动重发；
    ② 主动投递被全局打扰预算拦下（预算见底，该发的一条都没发出）；
    ③ 一次性 cron job 还没跑成（执行侧跑成即停用落盘——M7；挂在这里的是
    「开着且还没跑成/没跑成功过」的存量）。

    任何一类取不到只进 ``errors``，其余照常返回（与 ``build_overview`` 同口径）。
    内容纪律：只出字段不出正文——job 的 message 一律不给（``CronJob.public()``
    会带前 80 字，这里刻意不用它；目标 ``group:``/``private:`` 与 nudge 配置快照同口径，
    只在鉴权面出现）。
    """
    out: dict[str, Any] = {"errors": []}

    def _fail(section: str, exc: Exception) -> None:
        out["errors"].append(f"pending.{section}: {type(exc).__name__}")

    # ① 出站悬空投递：只读 ``recent``，**绝不用 take_uncertain**——那是一次性消费，
    #    启动通知认过的账不能再被面板再拿一次（否则看起来像没人认领过）。
    try:
        from agentcore import outbox

        uncertain = [_public_outbox_entry(e) for e in outbox.peek_uncertain()]
        out["outbox_uncertain"] = uncertain[-_PENDING_OUTBOX_MAX:]
    except Exception as e:
        out["outbox_uncertain"] = []
        _fail("outbox", e)

    # ② 被全局打扰预算拦下的投递。用进程内共享实例（与三个闸门同一份视图）：
    #    面板要回答的正是「闸门现在看到什么」，另起一个实例读文件反而可能和
    #    闸门的内存计数不一致。
    try:
        from agentcore.scheduler.notify_budget import get_notify_budget

        out["budget_blocked"] = get_notify_budget().blocked_snapshot()
    except Exception as e:
        out["budget_blocked"] = None
        _fail("budget_blocked", e)

    # ③ 待处理的一次性 job。判据是 **state.json 的 last_status**，不是「还在文件里」：
    # `deleteAfterRun` 从来没有删除实现（jobs.json 已回归纯配置、运行态只写
    # sidecar），跑成的 job 也会一直躺在文件里——按「还在文件里 + 开着」判定会让
    # 面板永久挂着一条假阳性（2026-11 评审 M6）。
    try:
        from agentcore.scheduler import jobs as jobs_mod

        rows, parse_errors = jobs_mod.load()
        now_ms = int(time.time() * 1000)
        pending = [
            {
                "id": j.id,
                "name": j.name,
                "to": j.to,
                "cron": j.cron,
                "tz": j.tz,
                "next_run_at_ms": j.next_run_at_ms,
                "last_status": j.last_status,
                # 到点没跑成（崩了/被预算拦了）比「还没到点」更该被看见
                "overdue": bool(j.next_run_at_ms and j.next_run_at_ms < now_ms),
            }
            for j in rows
            if j.delete_after_run and j.enabled and j.last_status != "ok"
        ]
        pending.sort(key=lambda r: (not r["overdue"], r["next_run_at_ms"] or 0))
        out["one_shot_jobs"] = pending[:_PENDING_JOBS_MAX]
        out["one_shot_jobs_total"] = len(pending)
        # jobs.json 里有解析不过的条目：那些任务一条都不会跑，必须让人知道
        out["one_shot_jobs_errors"] = len(parse_errors)
    except Exception as e:
        out["one_shot_jobs"] = []
        _fail("one_shot_jobs", e)

    return out


# ---------- 数据装配（never raises） ----------
async def build_overview() -> dict:
    """汇总总览数据。任何一块取不到只记 ``errors``，绝不影响其他块与 HTTP 200。"""
    out: dict[str, Any] = {"generated_at": time.time(), "errors": []}

    def _fail(section: str, exc: Exception) -> None:
        out["errors"].append(f"{section}: {type(exc).__name__}")

    # LLM 主/备实时线路（刚加的能力，主页最该看的一项）
    try:
        from agentcore.skills.registry import get_shared_llm_client

        out["llm"] = get_shared_llm_client().model_status()
    except Exception as e:
        out["llm"] = None
        _fail("llm", e)

    # 协议端连接：reverse-WS 下 driver.bots 只含**已连接**的 bot，空 = 没连上
    try:
        from nonebot import get_driver

        driver = get_driver()
        out["bots"] = [
            {"self_id": str(sid)} for sid in (getattr(driver, "bots", None) or {})
        ]
    except Exception as e:
        out["bots"] = []
        _fail("bots", e)

    # 预算（今日 + 成本 + 限额；历史累计带 TTL 缓存）
    try:
        from agentcore.budget import get_budget

        b = get_budget()
        day = b.today()
        now = time.monotonic()
        if now - _history_cache["at"] > _HISTORY_TTL:
            total = b.total()
            # 先算后记账：total() 一抛就把「at=now + value=None」一起写进去，
            # 5s 轮询下预算块要闪一分钟「读取失败」且 today 数据陪着一起丢
            _history_cache["at"] = now
            _history_cache["value"] = total
        out["budget"] = {
            "today": day,
            "cost_today": b.estimate_cost(),
            "daily_tokens": b.daily_tokens,
            "enforce": b.enforce,
            "history": _history_cache["value"],
        }
    except Exception as e:
        out["budget"] = None
        _fail("budget", e)

    # 组件：记忆后端 / 人格 / skill 数 / 知识库
    # key 先落默认值：取数失败时是 null 而不是"键不存在"（前端要能稳定渲染）
    out.setdefault("memory_backend", None)
    out.setdefault("skills", [])
    out.setdefault("persona_default", None)
    try:
        from nonebot import get_driver

        driver = get_driver()
        memory = getattr(driver, "_agent_memory", None)
        out["memory_backend"] = type(memory).__name__ if memory is not None else None
        engine = getattr(driver, "_agent_engine", None)
        skills = getattr(engine, "skills", None)
        out["skills"] = (
            [
                {"name": s.name, "permission": s.permission}
                for s in skills.skills.values()
            ]
            if skills is not None
            else []
        )
        pm = getattr(driver, "_agent_persona_manager", None)
        if pm is not None:
            default = pm.default()
            out["persona_default"] = default.name if default else None
        else:
            out["persona_default"] = None
    except Exception as e:
        _fail("components", e)

    try:
        from nonebot import get_driver

        kb = getattr(get_driver(), "_agent_kb", None)
        if kb is None:
            out["kb"] = None
        else:
            out["kb"] = {"stats": await kb.stats(), "describe": kb.describe()}
    except Exception as e:
        out["kb"] = None
        _fail("kb", e)

    # 运行时开关（这些函数本来就是调用时读 env，值即当前生效值）
    try:
        from plugins.qq_agent_adapter.group_context import context_enabled
        from plugins.qq_agent_adapter.pipeline import vision_enabled

        out["flags"] = {
            "group_context": context_enabled(),
            "vision": vision_enabled(),
        }
    except Exception as e:
        out["flags"] = None
        _fail("flags", e)

    # 待决定区（P4）：三类「发生了但没有结论」的悬空事项，单独成块——它们横跨
    # scheduler 与出站两个域，塞进上面任何一块都会破坏那一块的语义。取不到只进
    # errors，绝不影响其他块与 HTTP 200（与上面每一块同口径）。
    try:
        out["pending"] = _pending_decisions()
    except Exception as e:
        out["pending"] = None
        _fail("pending", e)
    out["recent_events"] = _recent_events(20)
    return out


# ---------- 设置视图（只读） ----------
# config.yaml 各段**允许展示**的键白名单：设置页是配置明细面，绝不做整段倒出——
# 万一将来有人在某个配置段里放了敏感值，白名单能兜住（与 overview 的"响应体
# 不得含 api_key/base_url/消息正文"同一纪律）。
_AGENT_CFG_KEYS = (
    "max_iterations",
    "extract_facts",
    "memory_facts_top_k",
    "memory_facts_threshold",
    "summary_enabled",
    "history_token_budget",
    "summary_max_tokens",
    "summary_fetch_limit",
    "summary_max_chars",
    "history_stale_after",
    "history_max_age_hours",
)
_ARCHIVE_KEYS = ("dir", "keep_days")
_BACKUP_KEYS = ("dir", "keep", "cron", "mirror_dir")


def _boot_config() -> dict:
    """读启动配置（``AGENT_CONFIG`` 指向的文件，默认 config.yaml）。

    与 ``__init__.py`` 启动路径读**同一份文件**——那里解析出的 CONFIG 是函数内
    局部量拿不到，设置页按需重读（几 KB 的 yaml，5s 轮询下开销可忽略）。
    """
    import yaml

    path = os.getenv("AGENT_CONFIG", "config.yaml")
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


# ---------- 备份面 ----------
# 只读面展示状态与列表；写操作（立即备份/删除/下载）都要 TOTP 两段确认。
# 列表刻意不做全量 verify：单份 183MB，5s 轮询会把磁盘读爆；校验是显式动作。
_backup_job: dict[str, Any] = {
    "running": False,
    "started_at": 0.0,
    "last": None,
    "last_error": None,
}
_backup_op_lock = asyncio.Lock()
_verify_lock = asyncio.Lock()

# 备份下载票据：POST 验完 2FA 后不再把文件体塞进 fetch 响应（183MB 读成 Blob
# 在手机/内嵌浏览器上会静默失败，2026-10-25 线上：200 后没有任何下载拉起）。
# 改为一次性 HttpOnly cookie + 浏览器原生 GET 流式落盘——URL 不带凭据，票据
# 90s、单次、绑定文件名与来源 IP；GET 只认这张票据，不再要求 Bearer 头
# （导航请求带不上自定义头）。
_DOWNLOAD_COOKIE = "agent_backup_dl"
_DOWNLOAD_TICKET_TTL = 90
_download_tickets: dict[str, dict[str, Any]] = {}


def _prune_download_tickets(now: float | None = None) -> None:
    at = time.time() if now is None else now
    for key in [k for k, v in _download_tickets.items() if v["exp"] <= at]:
        del _download_tickets[key]


def _issue_download_ticket(name: str, source_ip: str) -> str:
    _prune_download_tickets()
    ticket = secrets.token_urlsafe(32)
    _download_tickets[ticket] = {
        "name": name,
        "exp": time.time() + _DOWNLOAD_TICKET_TTL,
        "ip": source_ip,
    }
    return ticket


def _consume_download_ticket(ticket: str, source_ip: str) -> str | None:
    """一次性消费票据：过期/伪造/换 IP 都返回 None；拿不到就重新走确认。"""
    _prune_download_tickets()
    item = _download_tickets.pop(ticket, None)
    if not item:
        return None
    if item.get("ip") != source_ip:
        # 严格相等：一空一非空即拒（fail-closed，REVIEW L2）。双侧同空（签发与消费
        # 都拿不到 client 地址）仍相等放行——那是「双方都没有 IP 信息」，不是绕过。
        return None
    return str(item.get("name") or "")


def _backup_settings() -> dict:
    """备份配置口径与 ``__init__.py`` 启动路径一致：env > config.yaml > 默认。"""
    cfg: dict[str, Any] = {}
    try:
        cfg = _boot_config().get("backup") or {}
    except Exception:
        cfg = {}

    def _int(raw: Any, default: int) -> int:
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return default

    enabled = (os.getenv("AGENT_BACKUP_ENABLED", "1") or "").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }
    return {
        "enabled": enabled,
        "dir": os.getenv("AGENT_BACKUP_DIR") or cfg.get("dir") or "data/backups",
        "keep": _int(os.getenv("AGENT_BACKUP_KEEP") or cfg.get("keep"), 7),
        "mirror_dir": os.getenv("AGENT_BACKUP_MIRROR_DIR")
        or cfg.get("mirror_dir")
        or "",
    }


def _resolve_dir(raw: str) -> Path:
    """相对路径按 CWD 解析（与 bot 的 WorkingDirectory 一致），不 resolve symlink。"""
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    return p


def _backup_items(directory: Path) -> list[dict]:
    from agentcore.backup import list_backups

    now = time.time()
    out = []
    for it in list_backups(directory):
        p = Path(it["path"])
        out.append(
            {
                "name": it["name"],
                "bytes": it["bytes"],
                "mtime": it["mtime"],
                "kind": it["kind"],
                "age_h": max(0, int((now - it["mtime"]) / 3600)),
                "has_sha256": Path(f"{p}.sha256").is_file(),
            }
        )
    return out


def _find_backup(directory: Path, name: str) -> Path | None:
    """只认 ``list_backups`` 里精确存在的文件名：``../``、绝对路径、sidecar 全部进不来。"""
    if not name or Path(name).name != name:
        return None
    from agentcore.backup import list_backups

    for it in list_backups(directory):
        if it["name"] == name:
            return Path(it["path"])
    return None


def _nudge_service():
    """启动期注入的主动联系服务；未配置/未启用时为 None。"""
    try:
        from nonebot import get_driver

        return getattr(get_driver(), "_agent_nudge", None)
    except Exception:
        return None


_NUDGE_CONFIG_KEYS = (
    "enabled",
    "targets",
    "quiet_start",
    "quiet_end",
    "late_night_after",
    "late_night_extra_seconds",
    "min_idle_seconds",
    "first_min_seconds",
    "first_max_seconds",
    "second_delay_seconds",
    "goodbye_after_days",
    "max_unanswered",
    "busy_pause_seconds",
    "daily_cap_normal",
    "max_daily_total",
    "max_chars",
    "nickname",
    "tick_seconds",
    "retry_delay_seconds",
    "max_retry_delay_seconds",
    "max_failures",
    "hot_topics",
    "hot_poll_hours",
    "hot_tech_queries",
    "hot_general_queries",
    "hot_domain_terms",
    "hot_major_terms",
    "hot_banned_terms",
    "hot_source_blacklist",
    "hot_break_score",
    "hot_candidate_score",
    "hot_override_score",
    "breaking_override_cap",
    "hot_candidate_ttl_hours",
    "hot_dedupe_days",
    "hot_break_dedupe_hours",
    "hot_max_results",
    "hot_max_polls_per_day",
    "hot_tech_weight",
    "hot_general_weight",
    "memory_events",
    "event_lookahead_days",
    "event_max_pending",
    "event_followup_hours",
    "event_words",
)


def _nudge_config_payload(cfg) -> dict:
    """配置快照（无凭据；targets 是管理员自己的 QQ，与 provider endpoint 同口径）。"""
    return {key: getattr(cfg, key) for key in _NUDGE_CONFIG_KEYS}


async def build_nudge() -> dict:
    """主动联系页数据：配置 + 每目标状态 + 热点候选池 + 待问事件。"""
    from agentcore.scheduler.nudge import load_nudge_config

    svc = _nudge_service()
    try:
        seed = _boot_config()
    except Exception:
        seed = None
    cfg = load_nudge_config(config=seed)
    rows = await svc.status() if svc is not None else []
    events = await svc.events_all() if svc is not None else []
    return {
        "available": svc is not None,
        "config": _nudge_config_payload(cfg),
        "targets": rows,
        "hotspot": svc.hotspot_status() if svc is not None else {},
        "events": events,
    }


def _backup_job_payload() -> dict:
    job = dict(_backup_job)
    job.pop("_task", None)  # Task 不可 JSON 序列化，只为防 GC 持有
    last = job.get("last")
    if isinstance(last, dict):
        job["last"] = {
            k: v for k, v in last.items() if k not in {"path", "mirror_path"}
        }
    return job


async def build_backup() -> dict:
    """备份视图数据（只读）。取不到就置 null + errors，不猜、不补零。"""
    out: dict[str, Any] = {
        "generated_at": time.time(),
        "write_enabled": _write_enabled(),
        "errors": [],
        "job": _backup_job_payload(),
    }
    cfg = _backup_settings()
    out.update(
        {
            "enabled": cfg["enabled"],
            "dir": cfg["dir"],
            "keep": cfg["keep"],
            "mirror_dir": cfg["mirror_dir"],
        }
    )
    directory = _resolve_dir(cfg["dir"])
    try:
        items = _backup_items(directory)
        out["items"] = items
        out["latest"] = items[0] if items else None
        out["totals"] = {
            "count": len(items),
            "bytes": sum(i["bytes"] for i in items),
        }
        try:
            usage = shutil.disk_usage(
                directory if directory.exists() else directory.parent
            )
            out["disk"] = {
                "total": usage.total,
                "used": usage.used,
                "free": usage.free,
            }
        except OSError as e:
            out["disk"] = None
            out["errors"].append(f"disk: {type(e).__name__}")
    except Exception as e:
        out["items"] = None
        out["latest"] = None
        out["totals"] = None
        out["errors"].append(f"backups: {type(e).__name__}")
    mirror = cfg["mirror_dir"]
    # NAS/异地挂载掉线时 stat 可能卡住：只做一次 is_dir 且限时 1s，不递归列文件。
    readable = False
    if mirror:
        try:
            readable = await asyncio.wait_for(
                asyncio.to_thread(_resolve_dir(mirror).is_dir), timeout=1.0
            )
        except (TimeoutError, OSError):
            readable = False
    out["mirror"] = {
        "configured": bool(mirror),
        "dir": mirror,
        "readable": readable,
    }
    return out


def _memory_summary_from(cfg: dict) -> dict:
    """agent: 段 → 设置视图块。独立成纯函数：白名单纪律不依赖 driver 可单测。"""
    return {"effective": "boot", **{k: cfg.get(k) for k in _AGENT_CFG_KEYS}}


async def _collect_group_stats(store, start, end) -> list[dict]:
    """一个窗口内的每群聚合（Top5 / 词 / 小时直方图）。"""
    from agentcore.groupstats import config as gs_config
    from agentcore.groupstats import tokenize as gs_tokenize

    groups: list[dict] = []
    totals = await store.group_totals(start, end)
    for row in totals:
        gid = str(row.get("group_id") or "")
        if not gid:
            continue
        top = await store.user_ranking(gid, start, end, gs_config.top_n())
        total = await store.window_total(gid, start, end)
        names = await store.nicknames(gid, start, end)
        # 多取一些再按内容词过滤：旧数据（改口径前落库）里的虚词不会占满 Top-N
        raw_words = await store.word_freq(
            gid, start, end, max(_GROUP_STATS_WORDS * 6, 180)
        )
        counts = dict(raw_words)
        words = [
            (w, counts[w])
            for w in gs_tokenize.filter_words(
                counts,
                gs_config.extra_stopwords(),
                limit=_GROUP_STATS_WORDS,
            )
        ]
        hist = await store.hour_histogram(gid, start, end)
        groups.append(
            {
                "group_id": gid,
                "msgs": int(row.get("msgs") or 0),
                "users": int(row.get("users") or 0),
                "window_total": total,
                "top": [
                    {
                        "user_id": r["user_id"],
                        "nickname": names.get(str(r["user_id"])) or "",
                        "msgs": int(r.get("msgs") or 0),
                        "pct": round(int(r.get("msgs") or 0) / total * 100, 1)
                        if total
                        else 0.0,
                    }
                    for r in top
                ],
                "words": [{"word": w, "count": c} for w, c in words],
                "hours": {str(h): n for h, n in sorted(hist.items())},
            }
        )
    return groups


async def build_group_stats() -> dict:
    """群发言统计只读数据：**上周（完整）+ 本周（进行中）**，每群 Top5/词云/直方图。

    与其它 api 面同门禁（Bearer + CIDR，见 mount_web 的 _auth）。响应只含
    **聚合数据**（条数/词频/名片快照）——不含消息正文，符合 web 面不变量。

    返回结构：
    - ``windows``：``[{key,label,start,end,groups}]``，key = last/current；
    - ``window`` / ``groups``：**上周**的旧字段（向后兼容旧脚本/旧页面）。

    统计未开启/无 store 时返回 enabled=False 的空结构（页面显示"未开启"，
    不是报错——与 build_settings 的降级口径一致）。
    """
    from agentcore.groupstats import config as gs_config
    from agentcore.groupstats import ranking

    out: dict = {
        "enabled": False,
        "window": None,
        "groups": [],
        "windows": [],
        "generated_at": time.time(),
    }
    if not gs_config.enabled():
        return out
    last_start, last_end = ranking.previous_week()
    cur_start, cur_end = ranking.current_week()
    out["enabled"] = True
    out["window"] = {"start": last_start.isoformat(), "end": last_end.isoformat()}
    out["windows"] = [
        {
            "key": "last",
            "label": "上周",
            "start": last_start.isoformat(),
            "end": last_end.isoformat(),
            "groups": [],
        },
        {
            "key": "current",
            "label": "本周（进行中）",
            "start": cur_start.isoformat(),
            "end": cur_end.isoformat(),
            "groups": [],
        },
    ]
    try:
        from nonebot import get_driver

        store = getattr(get_driver(), "_agent_group_stats_store", None)
        if store is None:
            return out  # 功能开着但 store 没装配（启动降级）：空 groups
        last_groups = await _collect_group_stats(store, last_start, last_end)
        current_groups = await _collect_group_stats(store, cur_start, cur_end)
        out["groups"] = last_groups
        out["windows"][0]["groups"] = last_groups
        out["windows"][1]["groups"] = current_groups
    except Exception as e:
        # 取数失败不拖垮整个面：带上错误标记，页面其余部分照常渲染
        out["error"] = type(e).__name__
        logger.warning("build_group_stats failed", exc_info=True)
    return out


# provider 文件存在时，这些键只是迁移前的 legacy 入口：再写它们不会改变
# 实际路由（chat 走 provider_chain），必须显式拒写而不是静默无效。
LEGACY_MODEL_KEYS = {
    "LLM_MODEL",
    "LLM_MODELS",
    "LLM_FALLBACK_MODEL",
    "LLM_FALLBACK_BASE_URL",
    "LLM_FALLBACK_API_KEY",
}


def _has_providers() -> bool:
    try:
        from agentcore.skills.registry import get_shared_llm_client

        return get_shared_llm_client().has_providers()
    except Exception:
        return False


def _settings_rev(key: str) -> str:
    """设置项**当前落盘值**的摘要，写入时做乐观锁比对（P5）。

    两个管理员同时改同一个键时，后写者会静默把前者的值覆盖掉——页面看不出
    任何异常，只是别人的改动凭空消失。把「打开设置页时看到的版本」随写入
    请求带回，服务端在真正落盘前比对：不一致就 409 ``stale_revision``，
    让前端刷新后重试，而不是吃掉别人的改动。

    摘要取自**文件**而不是 ``os.environ``：boot 键改完进程里还是旧值，
    只信 environ 会让「已存盘待重启的值」和「运行中的值」被误判成同一版
    （与 ``_gate_value`` 同口径）。

    读不到文件时返回 ``"unknown"``：此时任何 base_rev 都对不上，写入被
    拒——宁可让管理员重试一次，也不在没有版本信息时放行覆盖。
    """
    from . import config_yaml as cy

    try:
        if key.startswith(cy.YAML_PREFIX):
            import yaml

            from .config_yaml import config_path

            data = yaml.safe_load(config_path().read_text(encoding="utf-8")) or {}
            cur: object = data
            for part in key[len(cy.YAML_PREFIX) :].split("."):
                cur = cur[part]  # type: ignore[index]
            raw = (
                "MISSING"
                if cur is None
                else json.dumps(cur, ensure_ascii=False, sort_keys=True, default=str)
            )
            seed = "yaml:" + key[len(cy.YAML_PREFIX) :] + "=" + raw
        else:
            from .config_write import env_file_path, parse_env_value, read_env_text

            raw = parse_env_value(read_env_text(env_file_path()), key)
            seed = "env:" + key + "=" + ("MISSING" if raw is None else raw)
    except Exception:
        logger.warning("settings rev 计算失败（%s），按未知版本处理", key)
        return "unknown"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def _stale_revision(key: str, base_rev: str) -> bool:
    """P5：``base_rev`` 与当前落盘值对不上 ⇒ 有人改过，这次写入必须拒。

    单独抽出来是为了**两处都用同一判据**：第一段（发确认码前）先挡一次，
    省掉管理员白跑一趟私聊取 2FA 码；第二段（写锁内）再挡一次，那才是
    真正无竞态的那道——两次确认之间隔着一个 2FA 往返，值随时可能变。
    """
    return bool(base_rev) and base_rev != _settings_rev(key)


def _env_settings_payload() -> dict:
    """全部 .env 设置项（schema 驱动设置页的数据源）。

    凭据/URL 类只回 ``is_set``，**永不回值**——与 ``model_status`` 的
    "响应体不含 api_key/base_url" 同一道纪律。``live`` 决定页面标"即时"
    还是"重启生效"。
    """
    from .settings_spec import ENV_SPECS, OPTIONS

    groups: dict[str, list[dict]] = {}
    secret_count = 0
    providers_active = _has_providers()
    for s in ENV_SPECS:
        if s.secret:
            # 凭据/URL 类**连键名都不出**：响应体不得含 api_key/base_url
            # （AGENTS.md 不变量，键名也算），页面只显示"另有 N 个走 SSH"。
            secret_count += 1
            continue
        raw = os.getenv(s.key)
        item: dict[str, Any] = {
            "key": s.key,
            "kind": s.kind,
            "group": s.group,
            "label": s.label or s.key,
            "description": s.description,
            "default": s.default,
            "live": s.live,
            "writable": s.writable,
            "secret": s.secret,
            "min": s.min_value,
            "max": s.max_value,
            "max_items": s.max_items,
            "item_max_len": s.item_max_len,
            "max_len": s.max_len,
            "cluster": s.cluster,
            "options": list(OPTIONS.get(s.key, ())),
            "legacy": providers_active and s.key in LEGACY_MODEL_KEYS,
            # P5 乐观锁：前端编辑时带回，写入前比对落盘值
            "rev": _settings_rev(s.key),
        }
        # provider 模式下 legacy 模型键的值可能内嵌 endpoint，不回显
        item["value"] = None if item.get("legacy") else raw
        item["is_set"] = bool(raw)
        groups.setdefault(s.group, []).append(item)
    return {
        "total": len(ENV_SPECS) - secret_count,
        "secret_count": secret_count,
        "writable": sum(1 for s in ENV_SPECS if s.writable),
        "groups": [{"name": name, "items": items} for name, items in groups.items()],
    }


def _search_providers_admin() -> tuple[list, bool]:
    """搜索源列表 + 降级标记（admin_view：含完整 endpoint，不含 key）。

    优先 search-providers.json（多源），缺失回落 env 单配置；**损坏**返回空
    列表 + degraded=True——运行态已回落 env 单源（M9：旧实现面板显示空、
    管理员无从知道实际在跑 env 回落源）。与 llm provider_status() 同口径：
    完整 endpoint 只在鉴权 web 面出现。
    """
    from agentcore.skills import search as _s
    from agentcore.skills import search_providers as sp

    try:
        return [p.admin_view() for p in sp.load().providers], False
    except FileNotFoundError:
        return [p.admin_view() for p in _s._env_single_provider()], False
    except sp.SearchProviderConfigError:
        logger.warning(
            "search-providers.json 损坏：面板标记降级（运行态回落 env 单源）"
        )
        return [], True


async def _search_probe_detail(provider) -> str:
    """探测搜索源连通性：发一个最小查询（max_results=1），失败返回原因。"""
    import httpx

    from agentcore.skills import search as _s

    try:
        client = _s.get_search_client().client
        await _s._search_items_one(provider, client, "test", 1, "zh-CN")
        return ""
    except httpx.HTTPStatusError as e:
        # 服务端回了状态码（401 鉴权 / 402 配额 / 404 端点...）：只回状态码。
        # 不回显上游响应体——其中可能含内部错误细节/回显请求（REVIEW-1b16fa7..
        # 9c2d3c1 M5：与 llm 侧 provider_probe_detail 的既定决策同口径；
        # 搜索 endpoint 完全 web 可配，回显体即半盲 SSRF 读原语）。
        return f"探测失败：HTTP {e.response.status_code}"
    except Exception as e:
        # 只回类型名：str(e) 可能含自配端点 URL（内网 host 名）
        return f"探测失败：{type(e).__name__}"


def _yaml_settings_payload() -> dict:
    """config.yaml 的可编辑标量项（列表类如 push.jobs 只展示、不可写）。"""
    from .config_yaml import YAML_OPTIONS, YAML_SPECS, config_path

    path = config_path()
    out: dict[str, Any] = {
        "path": str(path),
        "total": len(YAML_SPECS),
        "writable": sum(1 for s in YAML_SPECS if s.writable),
        "groups": [],
        "error": None,
    }
    try:
        import yaml

        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as e:
        out["error"] = type(e).__name__
        return out

    def _get(dotted: str):
        cur = data
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return None
            cur = cur[part]
        return cur

    groups: dict[str, list[dict]] = {}
    for s in YAML_SPECS:
        groups.setdefault(s.group, []).append(
            {
                "key": "yaml:" + s.path,
                "path": s.path,
                "kind": s.kind,
                "group": s.group,
                "label": s.label,
                "description": s.description,
                "default": s.default,
                "live": s.live,
                "writable": s.writable,
                "secret": False,
                "min": s.min_value,
                "max": s.max_value,
                "max_len": s.max_len,
                "cluster": s.cluster,
                "options": list(YAML_OPTIONS.get(s.path, ())),
                "value": _get(s.path),
                "is_set": _get(s.path) is not None,
                # P5 乐观锁：与 .env 侧同口径
                "rev": _settings_rev("yaml:" + s.path),
            }
        )
    out["groups"] = [{"name": n, "items": i} for n, i in groups.items()]
    return out


def _gate_value(gate_key: str | None):
    """从**文件**读簇开关（env 或 yaml）；缺失时回落进程 env / Schema 默认。

    必须读文件而不是 ``os.environ``：boot 键改了之后进程里还是旧值，
    只信 env 会让"已存盘待重启的关闭状态"被绕过。
    """
    if not gate_key:
        return None
    if gate_key.startswith("yaml:"):
        from .config_yaml import config_path

        try:
            import yaml

            data = yaml.safe_load(config_path().read_text(encoding="utf-8")) or {}
            cur = data
            for part in gate_key[5:].split("."):
                cur = cur[part]
            return bool(cur)
        except Exception:
            return None
    from .config_write import env_file_path, parse_env_value, read_env_text

    raw = None
    try:
        raw = parse_env_value(read_env_text(env_file_path()), gate_key)
    except Exception:
        raw = None
    if raw is None:
        raw = os.getenv(gate_key)
    if raw is None:
        from .settings_spec import ENV_SPECS

        spec = next((x for x in ENV_SPECS if x.key == gate_key), None)
        raw = spec.default if spec is not None else "1"
    # G（REVIEW 2026-11-02）：走 boolenv——旧手解把脏值静默按**开**处理
    # （配了 disabled 之类等于没关且无痕）；认不出时告警一次再回落默认（默认开）
    return env_flag(gate_key, raw, True)


def _clusters_payload(env_payload, yaml_payload) -> list[dict]:
    """把 env + config.yaml 的项并进簇，gate 项排第一。"""
    from .settings_spec import CLUSTERS

    by_cluster: dict[str, list[dict]] = {}
    for src in (env_payload, yaml_payload):
        for g in (src or {}).get("groups", []):
            for item in g["items"]:
                by_cluster.setdefault(item.get("cluster") or "advanced", []).append(
                    item
                )
    out: list[dict] = []
    for c in CLUSTERS:
        items = by_cluster.get(c.id, [])
        if not items and not c.gate_key:
            continue
        gate_value = _gate_value(c.gate_key) if c.gate_key else None
        if c.gate_key:
            items.sort(key=lambda it: 0 if it.get("key") == c.gate_key else 1)
        out.append(
            {
                "id": c.id,
                "title": c.title,
                "description": c.description,
                "gate_key": c.gate_key,
                "gate_value": gate_value,
                "enabled": gate_value is not False,
                "total": len(items),
                "writable": sum(1 for it in items if it.get("writable")),
                "items": items,
            }
        )
    return out


def _ensure_cluster_enabled(spec) -> None:
    """gate 为关时拒绝写同簇其余项（前端灰置只是提示，这里是真门）。"""
    from .settings_spec import CLUSTER_BY_ID

    c = CLUSTER_BY_ID.get(getattr(spec, "cluster", "") or "")
    if c is None or not c.gate_key:
        return
    item_key = getattr(spec, "key", None) or (
        "yaml:" + spec.path if hasattr(spec, "path") else ""
    )
    if item_key == c.gate_key:
        return
    if _gate_value(c.gate_key) is False:
        raise cw.ValueValidationError(f"cluster_disabled:{c.gate_key}")


def _validate_write(key: str, raw: object):
    """按 key 前缀分派校验；返回 ``(scope, spec, normalized, file_text)``。

    ``yaml:`` 前缀让 .env 与 config.yaml 共用同一套两段确认/审计/回滚，
    又不必给确认码再加一个 scope 维度（key 本身已经绑定进 HMAC）。
    """
    from . import config_yaml as cy

    if key.startswith(cy.YAML_PREFIX):
        try:
            spec, normalized, file_text = cy.validate_value(
                key[len(cy.YAML_PREFIX) :], raw
            )
        except ValueError as e:
            raise cw.ValueValidationError(str(e)) from None
        _ensure_cluster_enabled(spec)
        return "yaml", spec, normalized, file_text
    spec, normalized, file_text = cw.validate_value(key, raw)
    if key in LEGACY_MODEL_KEYS and _has_providers():
        raise cw.ValueValidationError("legacy_model_key")
    _ensure_cluster_enabled(spec)
    return "env", spec, normalized, file_text


async def build_settings() -> dict:
    """设置视图数据（**只读**）：当前生效值 + 生效时机，绝不包含写入能力。

    ``effective`` 标注的是**生效时机**而不是来源（env 还是 config.yaml 猜了
    也不可靠）：``live`` = 调用时读 env/实时对象，改完下次调用即生效；
    ``boot`` = 启动期装配进对象，改配置文件要重启才生效。降级口径与
    ``build_overview`` 相同：某块取不到只进 ``errors``，该块为 null。
    """
    out: dict[str, Any] = {"generated_at": time.time(), "errors": []}
    # 设置页据此决定是否渲染编辑入口（门禁 = CIDR 已配 + AGENT_WEB_WRITE=1）
    out["write_enabled"] = _write_enabled()

    def _fail(section: str, exc: Exception) -> None:
        out["errors"].append(f"{section}: {type(exc).__name__}")

    # 全部设置项（schema 驱动）：env 一份、config.yaml 一份
    try:
        out["settings"] = _env_settings_payload()
    except Exception as e:
        out["settings"] = None
        _fail("settings", e)
    try:
        out["config"] = _yaml_settings_payload()
    except Exception as e:
        out["config"] = None
        _fail("config", e)
    try:
        out["clusters"] = _clusters_payload(out.get("settings"), out.get("config"))
    except Exception as e:
        out["clusters"] = None
        _fail("clusters", e)

    # LLM 线路：model_status 只含模型名与线路类型，不含 api_key/base_url
    # （其 docstring 明文约定，返回值会经模型转述给用户）——设置页直接复用
    try:
        from agentcore.skills.registry import get_shared_llm_client

        client = get_shared_llm_client()
        out["llm"] = {
            "effective": "live",
            **(client.model_status() or {}),
            # 完整 endpoint 只在这里（鉴权 web 面）出现；model_status/skill 不含
            "providers": (client.provider_status() or {}).get("providers", []),
        }
    except Exception as e:
        out["llm"] = None
        _fail("llm", e)

    # 运行开关：这些函数本来就是调用时读 env，值即当前生效值
    try:
        from plugins.qq_agent_adapter.group_context import context_enabled
        from plugins.qq_agent_adapter.pipeline import vision_enabled
        from plugins.qq_agent_adapter.wakewords import load_wake_words

        out["runtime_flags"] = {
            "effective": "live",
            "vision": vision_enabled(),
            "group_context": context_enabled(),
            # 唤醒词是运营配置（README 明文的配置项），不是用户消息内容
            "wake_words": load_wake_words(),
        }
    except Exception as e:
        out["runtime_flags"] = None
        _fail("runtime_flags", e)

    # 预算：账本实时值
    try:
        from agentcore.budget import get_budget

        b = get_budget()
        out["budget"] = {
            "effective": "live",
            "daily_tokens": b.daily_tokens,
            "enforce": b.enforce,
            "today": b.today(),
            "cost_today": b.estimate_cost(),
        }
    except Exception as e:
        out["budget"] = None
        _fail("budget", e)

    # 记忆与摘要：engine.config = config.yaml 的 agent: 段（启动期装配），
    # 只取白名单键。例外：max_iterations 支持热更新（config_yaml.apply_runtime），
    # 运行值直接读 engine 属性，避免总览面板显示启动期旧值（REVIEW M-3）。
    try:
        from nonebot import get_driver

        engine = getattr(get_driver(), "_agent_engine", None)
        cfg = dict(getattr(engine, "config", None) or {})
        ms = _memory_summary_from(cfg)
        live_max = getattr(engine, "max_iterations", None)
        if live_max is not None:
            ms["max_iterations"] = int(live_max)
            ms["max_iterations_effective"] = "live"
        out["memory_summary"] = ms
    except Exception as e:
        out["memory_summary"] = None
        _fail("memory_summary", e)

    # RAG：kb 实例即启动期装配结果，describe() 是它的当前生效值
    try:
        from nonebot import get_driver

        kb = getattr(get_driver(), "_agent_kb", None)
        if kb is not None:
            out["rag"] = {"effective": "boot", **(kb.describe() or {})}
        else:
            # kb 未初始化也是"取不到"：必须留痕。否则"driver 已 init 但属性
            # 缺失"与"driver 未 init（这里直接抛）"两条路径行为不一致，
            # 设置页无从区分"没有 RAG"和"没取到"（全量套件实测踩过）
            out["rag"] = None
            _fail("rag", RuntimeError("kb_not_initialized"))
    except Exception as e:
        out["rag"] = None
        _fail("rag", e)

    # 备份归档：config.yaml（启动期生效；改 cron 后需重启——与 admin push 命令
    # 对 push.jobs 的既有口径一致）
    try:
        raw = _boot_config()
        archive = raw.get("archive") or {}
        backup = raw.get("backup") or {}
        out["backup_archive"] = {
            "effective": "boot",
            "archive": {k: archive.get(k) for k in _ARCHIVE_KEYS},
            "backup": {k: backup.get(k) for k in _BACKUP_KEYS},
        }
    except Exception as e:
        out["backup_archive"] = None
        _fail("backup_archive", e)

    # 模型页的 embedding / 搜索配置状态（2026-10-21）：与 llm 块并列，供
    # 「模型」标签渲染 M3/M4 面板。embedding 仍单源（字段名避开 base_url/api_key
    # 子串，用 endpoint_set/key_set）。生效时机：embedding 走 env 派生、启动期
    # 装配（boot）；搜索 providers 每次调用热读 JSON、保存即时生效（live）——
    # 旧注释与 effective 标注把两者一并写成「改后需重启」失实（REVIEW M6）。
    try:
        providers, providers_degraded = _search_providers_admin()
        from agentcore.skills.search_providers import FORMATS as _SEARCH_FORMATS

        out["model_config"] = {
            "effective": "boot",
            "embedding": {
                "model": os.getenv("EMBEDDING_MODEL") or "",
                "dim": os.getenv("EMBEDDING_DIM") or "",
                "endpoint_set": bool((os.getenv("EMBEDDING_BASE_URL") or "").strip()),
                "key_set": bool((os.getenv("EMBEDDING_API_KEY") or "").strip()),
            },
            "search": {
                "effective": "live",
                "lang": os.getenv("SEARCH_LANG") or "zh-CN",
                "max_results": os.getenv("SEARCH_MAX_RESULTS") or "5",
                "providers": providers,
                # M9：JSON 损坏时运行态回落 env 单源——面板如实标记，不装哑巴
                "degraded": providers_degraded,
                # 格式下拉的单一事实源（search_providers.FORMATS：有序注册表，
                # label 即展示名）——前端动态渲染，后端加格式无需再改 JS
                "formats": [
                    {"value": f, "label": label} for f, label in _SEARCH_FORMATS.items()
                ],
            },
        }
    except Exception as e:
        out["model_config"] = None
        _fail("model_config", e)

    return out


# ---------- 日志查看（只读） ----------
# 内容口径（2026-09-29 管理员决策，D4）：**原始日志不脱敏**——matcher 的
# [msg]/[reply] 行含消息正文前 200 字（_log_text(text, 200)），这是与"响应体
# 不含消息正文"不变量之间**显式批准的例外**（AGENTS.md §4 已注明）。运维可用
# AGENT_LOG_CONTENT=0 关闭正文落盘。门禁与 settings 相同（Bearer + 可选 CIDR），
# README 明示"拿到 token 即可读日志"。
_LOG_FILE_RE = re.compile(r"^agent\.log(\.\d{4}-\d{2}-\d{2})?$")
_LOG_LINE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) ([A-Z]+) ([\w.]+): (.*)$",
    re.DOTALL,
)
_LOG_WINDOW_DEFAULT = 64 * 1024
_LOG_WINDOW_MAX = 256 * 1024
_LOG_DOWNLOAD_MAX = 200 * 1024 * 1024
_LOG_GREP_MAX = 100
_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def _log_dir() -> Path:
    """与 agentcore.logging_setup.DIR_ENV 同源（复制常量避免 import 期耦合）。"""
    return Path(os.getenv("AGENT_LOG_DIR", "data/logs"))


def _safe_log_name(name: str) -> str | None:
    """日志文件名白名单：只允许 agent.log 与其轮转名，其余（含任何路径分隔
    符、编码绕行）一律 None——目录本身钉死在 AGENT_LOG_DIR，文件名不得携带
    任何路径成分。"""
    name = str(name or "")
    return name if _LOG_FILE_RE.fullmatch(name) else None


def list_log_files() -> dict:
    """可查看的日志文件清单（最新在前）。任何失败返回空清单不抛。"""
    out: dict[str, Any] = {"generated_at": time.time(), "files": [], "errors": []}
    try:
        d = _log_dir()
        files = []
        for p in d.iterdir():
            if not _LOG_FILE_RE.fullmatch(p.name):
                continue
            st = p.stat()
            files.append(
                {
                    "name": p.name,
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                    "current": p.name == "agent.log",
                }
            )
        files.sort(key=lambda x: x["mtime"], reverse=True)
        out["files"] = files
    except Exception as e:
        out["errors"].append(f"list: {type(e).__name__}")
    return out


def _parse_log_lines(text: str) -> list[dict]:
    """按 ``logging`` 格式拆结构化字段；异常栈等续行归并进上一条。"""
    entries: list[dict] = []
    for line in text.split("\n"):
        if not line:
            continue
        m = _LOG_LINE_RE.match(line)
        if m:
            entries.append(
                {
                    "ts": m.group(1),
                    "level": m.group(2),
                    "logger": m.group(3),
                    "msg": m.group(4),
                }
            )
        elif entries:
            entries[-1]["msg"] += "\n" + line
        # 无前导条目的残行：行对齐后理论上不出现，丢弃
    return entries


def read_log_window(
    name: str,
    *,
    window: int = _LOG_WINDOW_DEFAULT,
    after: int = 0,
    levels: tuple[str, ...] = (),
    module: str = "",
    grep: str = "",
) -> dict:
    """tail 读取一个日志窗口，结构化返回。

    - ``after`` 增量游标：从上次 ``end_offset`` 续读；游标超过当前大小（轮转/
      截断）时置 ``reset`` 回到尾部窗口
    - 行对齐：尾部窗口切在半行上时丢弃首残行；增量窗口切在半行上时丢弃**尾**
      残行并回退 ``end_offset``——任何路径下页面都不会出现半个时间戳
    - 过滤三条件 AND，只作用于本窗口（增量模式下被滤掉的行不追补，口径见 README）
    """
    out: dict[str, Any] = {
        "file": name,
        "lines": [],
        "errors": [],
        "generated_at": time.time(),
    }
    safe = _safe_log_name(name)
    if safe is None:
        out["errors"].append("file: invalid_name")
        return out
    path = _log_dir() / safe
    try:
        size = path.stat().st_size
    except OSError as e:
        out["errors"].append(f"stat: {type(e).__name__}")
        return out
    out["size"] = size
    after = max(0, int(after))
    window = max(1024, min(int(window), _LOG_WINDOW_MAX))
    reset = after > size
    if reset:
        after = 0
    try:
        with path.open("rb") as f:
            if after:
                f.seek(after)
                chunk = f.read(window)
                out["start_offset"] = after
                # 尾残行回退：最后一个 \n 之后不算完整行
                last_nl = chunk.rfind(b"\n")
                if last_nl == -1:
                    out["end_offset"] = after  # 窗口内没有完整行，游标原地等下一条
                    out["truncated"] = False
                    out["reset"] = reset
                    return out
                chunk = chunk[: last_nl + 1]
                end_offset = after + last_nl + 1
            else:
                window_start = max(0, size - window)
                f.seek(window_start)
                chunk = f.read(window)
                text = chunk.decode("utf-8", errors="replace")
                dropped = text.find("\n") + 1 if size > window else 0
                text = text[dropped:]
                out["start_offset"] = window_start + dropped
                end_offset = size
                out["truncated"] = size > window
    except OSError as e:
        out["errors"].append(f"read: {type(e).__name__}")
        return out
    lines = _parse_log_lines(chunk.decode("utf-8", errors="replace"))
    if levels:
        lines = [x for x in lines if x["level"] in levels]
    if module:
        lines = [x for x in lines if x["logger"].startswith(module)]
    if grep:
        # 字面量子串匹配整行原文（含时间戳），不做正则——免 ReDoS 面
        lines = [
            x
            for x in lines
            if grep in f"{x['ts']} {x['level']} {x['logger']}: {x['msg']}"
        ]
    out["lines"] = lines
    out["returned"] = len(lines)
    out["end_offset"] = end_offset
    out["reset"] = reset
    out["truncated"] = out.get("truncated", False)
    return out


# ---------- HTTP 面 ----------
# 页面（HTML+CSS+JS，自包含、不引任何外部资源——这是局域网管理页，不能依赖外网）。
# **必须是 raw string**：内容里的反斜杠要原样进浏览器（如 JS 的 join("\n")）。
# 普通三引号会把 \n 吃成真实换行 → 整个 <script> 语法错误、页面白屏，
# 而且只有浏览器（或 node --check）才看得出来，pytest 抓不到。
_PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Cache-Control" content="no-cache, no-store, must-revalidate">
<meta http-equiv="Pragma" content="no-cache">
<meta http-equiv="Expires" content="0">
<title>agent-demo 总览</title>
<style>
:root{
  --paper:#f5f4f1; --paper-2:#efeeea; --ink:#111111; --ink-soft:#3a3a3a;
  --muted:#8a8782; --line:#111111; --line-soft:#cbc9c3; --white:#fff;
  --alert:#b23c2a;
  --sans:'Inter',-apple-system,BlinkMacSystemFont,'Segoe UI','Microsoft YaHei','PingFang SC','Hiragino Sans GB',sans-serif;
  --mono:'JetBrains Mono',ui-monospace,SFMono-Regular,Consolas,'Liberation Mono',Menlo,monospace;
  --pad:clamp(18px,3.6vw,54px); --maxw:1440px; --ease:cubic-bezier(.2,.7,.2,1);
}
*,*::before,*::after{box-sizing:border-box}
[hidden]{display:none!important}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--paper);color:var(--ink);font-family:var(--sans);
  font-size:15px;line-height:1.6;-webkit-font-smoothing:antialiased}
::selection{background:var(--ink);color:var(--paper)}
:focus-visible{outline:1px solid var(--ink);outline-offset:3px}
h1,h2,h3,p{margin:0}
input,button{font:inherit;color:inherit}
.mono{font-family:var(--mono);font-size:11px;font-weight:400;letter-spacing:.14em;text-transform:uppercase}
.wrap{width:100%;max-width:var(--maxw);margin:0 auto;padding:0 var(--pad)}

/* 页眉 ------------------------------------------------------------------ */
.hdr{position:sticky;top:0;z-index:10;background:var(--paper);border-bottom:1px solid var(--line)}
.hdr__in{display:flex;align-items:center;gap:18px;height:56px}
.hdr__brand{display:flex;align-items:baseline;gap:12px;min-width:0}
.hdr__mark{font-size:13px;line-height:1}
.hdr__name{font-family:var(--mono);font-size:13px;font-weight:600;letter-spacing:.2em}
.hdr__sub{color:var(--muted)}
.hdr__right{margin-left:auto;color:var(--muted);white-space:nowrap}
.dot{display:inline-block;width:7px;height:7px;border:1px solid var(--line);
  border-radius:var(--radius-pill,999px);margin-right:7px;vertical-align:1px}
.dot--on{background:var(--ink)}
.dot--off{background:repeating-linear-gradient(45deg,var(--ink) 0 1px,transparent 1px 4px)}

/* 斜纹分隔条（点阵/工程图纸感） ---------------------------------------- */
.hatch{height:16px;border-top:1px solid var(--line);border-bottom:1px solid var(--line);
  background-image:repeating-linear-gradient(45deg,var(--ink) 0 1px,transparent 1px 5px);
  background-size:auto 100%;opacity:.55}
@media (prefers-reduced-motion:no-preference){
  .hatch{background-size:254.5585px 100%;animation:hatchFlow 32s linear infinite}
  @keyframes hatchFlow{to{background-position:-254.5585px 0}}
}

/* 视图切换 -------------------------------------------------------------- */
.tabs{display:flex;gap:8px;margin:22px 0 20px}
.btn.back-btn{display:none}
.tab{font-family:var(--mono);font-size:11px;letter-spacing:.14em;text-transform:uppercase;
  background:none;border:1px solid var(--line-soft);color:var(--muted);
  padding:8px 16px;cursor:pointer;transition:border-color var(--ease),color var(--ease)}
.tab:hover{border-color:var(--ink);color:var(--ink)}
.tab.is-on{border-color:var(--line);color:var(--ink);background:var(--paper-2)}

/* 日志查看 -------------------------------------------------------------- */
.logbar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:18px 0 10px}

/* 受控写入 -------------------------------------------------------------- */
.wrow{display:flex;align-items:center;justify-content:space-between;gap:10px;
  padding:7px 0;border-bottom:1px solid var(--paper-2)}
.wk{display:flex;flex-direction:column;gap:2px;font-size:12px;color:var(--ink)}
.sel,.inp{font-family:var(--mono);font-size:11px;letter-spacing:.06em;background:var(--white);
  border:1px solid var(--line-soft);color:var(--ink);padding:7px 10px}
.sel:focus,.inp:focus{border-color:var(--line);outline:none}
.inp{width:min(240px,44vw)}
.logauto{display:flex;align-items:center;gap:6px;color:var(--ink-soft);cursor:pointer}
.logmeta{color:var(--muted);margin:0 0 8px}
.logpre{background:var(--white);border:1px solid var(--line-soft);padding:12px 14px;
  max-height:70vh;overflow:auto;font-size:11px;line-height:1.7;letter-spacing:0;
  white-space:pre-wrap;word-break:break-all;text-transform:none}
.logpre div{padding:1px 0;border-bottom:1px solid var(--paper-2)}
.logph{color:var(--muted)}
.lv--err{color:var(--alert)}
.lv--warn{color:#8a6d1a}

/* 记忆星云 -------------------------------------------------------------- */
.nebwrap{display:flex;flex-direction:column;gap:10px}
.nebhd{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.nebhd .mono{color:var(--muted)}
.nebhd .btn{margin-left:auto}
.nebbody{display:grid;grid-template-columns:minmax(0,1fr) 272px;gap:12px;align-items:start}
.nebcanvas{position:relative;height:min(64vh,520px);min-height:320px;border:1px solid var(--line);
  background:#0a0a0d;overflow:hidden;touch-action:none;cursor:grab}
.nebcanvas:active{cursor:grabbing}
.nebcanvas canvas{position:absolute;left:0;top:0;width:100%;height:100%;display:block}
/* 覆盖层只用来画 hover 高亮：不设 pointer-events:none 它会吃掉所有
   pointerdown/pointermove，主画布上的拖动/滚轮/点击全部失效（实测踩过） */
.nebcanvas canvas#nebCv2{pointer-events:none}
.nebtip{position:absolute;left:10px;top:9px;color:#7d7a72;font-size:10px;letter-spacing:.12em;
  line-height:1.7;pointer-events:none}
.nebcard{position:absolute;right:10px;bottom:10px;border:1px solid #2b2b33;
  background:rgba(12,12,16,.86);color:#cfccc2;padding:7px 10px;font-size:10px;line-height:1.7;
  min-width:172px;min-height:18px;pointer-events:none}
.nebcard b{color:#f0ece0}
.nebcard i{color:#7d7a72;font-style:normal}
.nebdetail{border:1px solid var(--line);background:var(--white);padding:11px 12px;
  height:min(64vh,520px);min-height:320px;overflow:auto;font-size:12px;line-height:1.65}
.nebdhd{display:flex;align-items:center;gap:8px;margin:0 0 9px;padding-bottom:7px;
  border-bottom:1px solid var(--line-soft)}
.nebdhd b{font-size:12px;font-weight:600;min-width:0;overflow:hidden;text-overflow:ellipsis}
.nebdhd .btn{margin-left:auto;padding:3px 8px;font-size:10px}
.nebdrow{padding:7px 0;border-bottom:1px solid var(--paper-2)}
.nebdrow:last-child{border-bottom:0}
.nebdrow u{display:block;text-decoration:none;color:var(--muted);font-size:10px;
  font-family:var(--mono);letter-spacing:.08em;margin:0 0 3px}
.nebdtxt{white-space:pre-wrap;word-break:break-word;color:var(--ink-soft)}
.nebdmeta{color:var(--muted);font-size:10px;margin:9px 0 0;letter-spacing:.04em}
.nebdph{color:var(--muted);font-size:11px}
.neblegend{display:flex;gap:16px;flex-wrap:wrap;color:var(--muted)}
.neblegend span{display:flex;align-items:center;gap:6px}
.nebdot{display:inline-block;width:7px;height:7px;border-radius:50%;background:#8a8782}
.nebdot--fact{background:#e9e5d8;box-shadow:0 0 6px #e9e5d8}
.nebdot--kb{background:#575765}
.nebdot--session{background:#8fb4d0;box-shadow:0 0 5px #8fb4d0}
.nebdot--orbit{background:#4a5a6a}
.nebgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(148px,1fr));
  border-top:1px solid var(--line)}
.nebcell{padding:9px 12px 9px 0;border-bottom:1px solid var(--line)}
.nebcell b{display:block;font-family:var(--mono);font-size:15px}
.nebcell i{display:block;font-style:normal;font-size:11px;color:var(--muted)}
@media (max-width:900px){
  .nebbody{grid-template-columns:1fr}
  .nebdetail{height:auto;max-height:340px}
}

/* 登录门：全屏点阵纸底 + 四角准星 + 侧刻度尺 + 卡片边框延伸线 ----------------
   （版式参照 xiaji-home 内容后台：排版打样的对位标记语言）
   卡片四条边线各自向屏幕四边延伸（「裁切标记」）：线画在卡片层之下，
   穿过卡片的部分被实心卡片底盖住，看起来就是「从边距长进来、消失在卡片后面」。 */
.gate{position:fixed;inset:0;z-index:60;display:flex;align-items:center;justify-content:center;
  overflow:hidden;padding:24px;background-color:var(--paper);color:var(--ink);
  background-image:radial-gradient(circle,rgba(17,17,17,0.075) 1px,transparent 1.1px);
  background-size:17px 17px}
.gate__tag{position:absolute;top:26px;left:clamp(24px,5vw,72px);font-size:11px;letter-spacing:.18em;color:var(--ink-soft)}
.gate__tag--r{left:auto;right:clamp(24px,5vw,72px);color:var(--muted)}
.gate__foot{position:absolute;left:clamp(24px,5vw,72px);bottom:26px;font-size:11px;letter-spacing:.12em;color:var(--muted)}
.gate__foot--r{left:auto;right:clamp(24px,5vw,72px);text-align:right}
/* 四角十字准星 */
.gate__mark{position:absolute;width:15px;height:15px}
.gate__mark::before,.gate__mark::after{content:'';position:absolute;background:var(--ink-soft)}
.gate__mark::before{left:0;right:0;top:50%;height:1px}
.gate__mark::after{top:0;bottom:0;left:50%;width:1px}
.gate__mark--tl{top:14px;left:14px}
.gate__mark--tr{top:14px;right:14px}
.gate__mark--bl{bottom:14px;left:14px}
.gate__mark--br{bottom:14px;right:14px}
/* 屏幕两侧的刻度尺（仪器面板语言） */
.gate__ticks{position:absolute;top:50%;transform:translateY(-50%);width:9px;height:34vh;
  background:repeating-linear-gradient(to bottom,var(--line-soft) 0 1px,transparent 1px 11px)}
.gate__ticks--l{left:22px}
.gate__ticks--r{right:22px}
/* 面板与四条延伸线 */
.gate__panel{position:relative;width:min(460px,100%)}
/* 卡片两侧的纵向标注线：贴着卡片边框各两条（一实一点），上下贯穿全屏 */
.gate__vrules{position:absolute;top:0;bottom:0;width:56px;pointer-events:none}
.gate__vrules--l{right:100%}
.gate__vrules--r{left:100%}
.gate__vrules::before{content:'';position:absolute;top:0;bottom:0;width:1px;
  background:linear-gradient(to bottom,transparent,var(--line-soft) 40px,var(--line-soft) calc(100% - 40px),transparent)}
.gate__vrules::after{content:'';position:absolute;top:0;bottom:0;width:1px;opacity:.55;
  background:repeating-linear-gradient(to bottom,var(--line-soft) 0 5px,transparent 5px 12px)}
.gate__vrules--l::before{right:22px}
.gate__vrules--l::after{right:46px}
.gate__vrules--r::before{left:22px}
.gate__vrules--r::after{left:46px}
.gate__rule{position:absolute;background:var(--line);z-index:0}
/* 延伸线的远端各落一枚小方点节点（8 个，图纸的定位标记） */
.gate__rule::before,.gate__rule::after{content:'';position:absolute;width:5px;height:5px;background:var(--ink)}
.gate__rule--t::before{left:30px;top:50%;transform:translateY(-50%)}
.gate__rule--t::after{right:30px;top:50%;transform:translateY(-50%)}
.gate__rule--b::before{left:30px;bottom:50%;transform:translateY(50%)}
.gate__rule--b::after{right:30px;bottom:50%;transform:translateY(50%)}
.gate__rule--l::before{top:30px;left:50%;transform:translateX(-50%)}
.gate__rule--l::after{bottom:30px;left:50%;transform:translateX(-50%)}
.gate__rule--r::before{top:30px;right:50%;transform:translateX(50%)}
.gate__rule--r::after{bottom:30px;right:50%;transform:translateX(50%)}
.gate__rule--t{left:50%;top:0;width:100vw;height:1.5px;transform:translate(-50%,-50%)}
.gate__rule--b{left:50%;bottom:0;width:100vw;height:1.5px;transform:translate(-50%,50%)}
.gate__rule--l{top:50%;left:0;width:1.5px;height:100vh;transform:translate(-50%,-50%)}
.gate__rule--r{top:50%;right:0;width:1.5px;height:100vh;transform:translate(50%,-50%)}

/* 开场编排：主线四条沿各自方向推进进场，卡片先淡入，结构线与标注线随后 */
@keyframes gate-in-t{from{transform:translate(calc(-50% - 100vw),-50%)}to{transform:translate(-50%,-50%)}}
@keyframes gate-in-b{from{transform:translate(calc(-50% + 100vw),50%)}to{transform:translate(-50%,50%)}}
@keyframes gate-in-l{from{transform:translate(-50%,calc(-50% - 100vh))}to{transform:translate(-50%,-50%)}}
@keyframes gate-in-r{from{transform:translate(50%,calc(-50% + 100vh))}to{transform:translate(50%,-50%)}}
@keyframes gate-in-h-left{from{transform:translate(calc(-50% - 100vw),0)}to{transform:translate(-50%,0)}}
@keyframes gate-in-h-right{from{transform:translate(calc(-50% + 100vw),0)}to{transform:translate(-50%,0)}}
@keyframes gate-in-v-top{from{transform:translateY(-100vh)}to{transform:translateY(0)}}
@keyframes gate-in-v-bottom{from{transform:translateY(100vh)}to{transform:translateY(0)}}
@keyframes gate-card-in{from{opacity:0;transform:translateY(18px)}to{opacity:1;transform:translateY(0)}}
@keyframes gate-fade{from{opacity:0}to{opacity:1}}
.gate__rule--t{animation:gate-in-t .75s var(--ease) .3s both}
.gate__rule--l{animation:gate-in-l .75s var(--ease) .5s both}
.gate__rule--r{animation:gate-in-r .75s var(--ease) .65s both}
.gate__rule--b{animation:gate-in-b .75s var(--ease) .8s both}
.gate__vrules--l{animation:gate-in-v-top .9s var(--ease) .9s both}
.gate__vrules--r{animation:gate-in-v-bottom .9s var(--ease) 1.05s both}
.gate__card{animation:gate-card-in .6s var(--ease) .12s both}
.gate__bar::after{animation:gate-in-h-right .7s var(--ease) .95s both}
.gate__no::after{animation:gate-in-h-left .7s var(--ease) 1.05s both}
.gate__session::before{animation:gate-in-h-left .7s var(--ease) 1.15s both}
.gate__row::before{animation:gate-in-h-right .7s var(--ease) 1.25s both}
.gate__tag,.gate__foot{animation:gate-fade .6s var(--ease) 1.4s both}
.gate__ticks{animation:gate-fade .6s var(--ease) 1.2s both}
.gate__mark{animation:gate-fade .6s var(--ease) 1.3s both}
/* 进场编排带 1s+ 延迟：reduced-motion 下必须把延迟一并清零，否则元素停在
   opacity:0 的首帧（下面的全局 reduced-motion 只清了 duration，不管 delay） */
@media (prefers-reduced-motion:reduce){
  .gate,.gate *,.gate *::before,.gate *::after{animation-duration:.01ms!important;animation-delay:0s!important}
}

/* 卡片（实心纸底，盖住穿过自己的线） */
.gate__card{position:relative;z-index:1;background:var(--paper);border:1.5px solid var(--line);
  box-shadow:8px 8px 0 rgba(17,17,17,0.08)}
.gate__bar,.gate__no,.gate__row,.gate__session{position:relative}
/* 卡片内的结构分隔线延伸贯穿全屏：伪元素以分隔线为中心横贯 100vw，
   卡片内的部分与 border 重合（同色同宽看不出），卡片外露出「从边距长进来」 */
.gate__bar::after,.gate__no::after,.gate__row::before,.gate__session::before{
  content:'';position:absolute;left:50%;width:100vw;height:1px;background:var(--line-soft);
  transform:translateX(-50%);pointer-events:none;z-index:-1}
.gate__bar::after{bottom:-1px}
.gate__no::after{bottom:-1px}
.gate__row::before{top:-1px}
.gate__session::before{top:-1px}

.gate__bar{display:flex;align-items:center;justify-content:space-between;padding:13px 32px;
  border-bottom:1px solid var(--line);font-size:10.5px;letter-spacing:.18em;color:var(--ink-soft)}
.gate__bar span:last-child{color:var(--muted)}
.gate__form{display:flex;flex-direction:column;padding:34px 32px 28px}
/* 章节编号行：站点里「01 / 02 / 03」的板式语言 */
.gate__no{display:flex;align-items:baseline;justify-content:space-between;font-size:10.5px;
  letter-spacing:.14em;color:var(--muted);border-bottom:1px solid var(--line-soft);
  padding-bottom:12px;margin-bottom:30px}
.gate__welcome{margin:0 0 8px;font-size:30px;font-weight:800;letter-spacing:.02em}
.gate__sub{margin:0 0 40px;font-size:13px;color:var(--muted)}
.gate__labelrow{display:flex;align-items:baseline;justify-content:space-between;
  /* 和输入条同一档内边距：标签、正文、右侧按钮站在同一条竖向基准线上 */
  padding:0 10px 0 14px}
.gate__label{font-size:11px;letter-spacing:.1em;color:var(--ink-soft);margin-bottom:6px}
.gate__labelen{font-size:10px;letter-spacing:.14em;color:var(--muted)}
/* 输入条：只留底部一条 1px 细线，像印刷表单上的填写栏。
   聚焦时不套方框 —— 而是「把这一格填进纸面」：
   极轻的纸色底 + 底线转墨 + 左侧定位块长出来 + 刻度尺淡出 */
.gate__field{position:relative;display:flex;align-items:center;padding:0 10px 0 14px;
  border-bottom:1px solid var(--line-soft);background:transparent;
  transition:border-bottom-color .2s var(--ease),background-color .2s var(--ease)}
/* 填写刻度尺：输入条下方一排细刻度（图纸的填写栏语言） */
.gate__field::before{content:'';position:absolute;left:0;right:0;bottom:-8px;height:5px;
  background:repeating-linear-gradient(to right,var(--line-soft) 0 1px,transparent 1px 13px);
  opacity:.55;pointer-events:none;transition:opacity .2s var(--ease)}
/* 左侧定位块：聚焦时从中间长出来，标出「正在填这一格」 */
.gate__field::after{content:'';position:absolute;left:0;top:50%;width:2px;height:0;background:var(--ink);
  transform:translateY(-50%);transition:height .22s var(--ease);pointer-events:none}
.gate__field:focus-within{border-bottom-color:var(--ink);background:var(--paper-2)}
.gate__field:focus-within::before{opacity:0}
.gate__field:focus-within::after{height:20px}
.gate__field,.gate__field:focus-within,.gate__input,.gate__input:focus,.gate__input:focus-visible{
  outline:none;box-shadow:none}
/* 墨色焦点线只在「token 不对」时用：出错才值得多一条线 */
.gate__caret{position:absolute;left:0;right:0;bottom:-1.5px;height:2px;background:var(--ink);
  transform:scaleX(0);transform-origin:left;transition:transform .35s var(--ease);pointer-events:none}
/* token 不对：底线变红 + 整条抖动（gate__field--error 由 JS 在验证失败时挂上） */
.gate__field--error{border-bottom-color:var(--alert);animation:gate-shake .4s var(--ease)}
.gate__field--error::after{background:var(--alert)}
.gate__field--error .gate__caret{background:var(--alert);transform:scaleX(1)}
@keyframes gate-shake{20%{transform:translateX(-7px)}40%{transform:translateX(7px)}
  60%{transform:translateX(-4px)}80%{transform:translateX(4px)}}
.gate__caps{margin:10px 0 0;font-size:11px;letter-spacing:.08em;color:var(--alert)}
.gate__input{flex:1;min-width:0;border:0;background:transparent;font:inherit;font-size:15px;
  /* 上下留够呼吸，左右交给输入条自己的内边距 —— 聚焦时底色块才不会撑出边缘 */
  padding:15px 0 14px;color:var(--ink);caret-color:var(--ink);outline:none;box-shadow:none;
  appearance:none;-webkit-appearance:none}
.gate__input::placeholder{color:var(--muted);opacity:.55;transition:opacity .2s var(--ease)}
.gate__field:focus-within .gate__input::placeholder{opacity:.38}
/* 浏览器自动填充会把输入框涂成淡黄/淡蓝，和纸面不搭：
   用等大面积的内阴影盖住它，文字与光标仍保持墨色 */
.gate__input:-webkit-autofill,.gate__input:-webkit-autofill:hover,.gate__input:-webkit-autofill:focus{
  -webkit-text-fill-color:var(--ink);-webkit-box-shadow:0 0 0 1000px var(--paper-2) inset;
  caret-color:var(--ink);transition:background-color 99999s ease-out 0s}
.gate__show{border:0;background:none;font-family:var(--mono);font-size:11px;letter-spacing:.06em;
  color:var(--muted);cursor:pointer;padding:6px 0 6px 12px;outline:none;transition:color .15s var(--ease)}
.gate__show:hover{color:var(--ink)}
/* 键盘走到这里时用下划线提示，而不是再画一个方框 */
.gate__show:focus-visible{color:var(--ink);text-decoration:underline;text-underline-offset:3px;outline:none}
.gate__submit{margin-top:40px;border:1px solid var(--line);background:var(--ink);color:var(--paper);
  font:inherit;font-size:14px;font-weight:600;letter-spacing:.28em;
  text-indent:.28em; /* 视觉居中补偿字距 */
  padding:14px 0;cursor:pointer;
  transition:opacity .15s var(--ease),background .15s var(--ease)}
.gate__submit:hover:not(:disabled){background:var(--ink-soft)}
.gate__submit:disabled{opacity:.4;cursor:not-allowed}
.gate__err{color:var(--alert);margin-top:12px;letter-spacing:.06em;text-transform:none;
  font-family:var(--sans);font-size:12.5px;white-space:pre-wrap}
.gate__err:empty{display:none}

/* 会话信息面板：左会话 · 右认证 —— 面板顶线横贯 100vw（结构线见上） */
.gate__session{display:grid;grid-template-columns:1fr 1.15fr;gap:26px;
  border-top:1px solid var(--line-soft);margin-top:34px;padding-top:16px}
.gate__sesscol{display:flex;flex-direction:column;gap:9px;min-width:0}
.gate__sesskey{font-size:10px;letter-spacing:.14em;color:var(--muted)}
.gate__sessval{font-size:12.5px;color:var(--ink);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.gate__row{margin-top:48px;padding-top:16px;border-top:1px solid var(--line-soft);
  display:flex;justify-content:space-between;font-size:11.5px;color:var(--muted)}
.gate__row a{color:var(--ink-soft);text-decoration:none}
.gate__row a:hover{color:var(--ink);text-decoration:underline}

/* 矮窗口（笔记本半屏 / 横屏手机）：会话面板整块收起，卡片按「一屏放下」重排 */
@media (max-height:700px){
  .gate__session{display:none}
  .gate__sub{margin-bottom:24px}
  .gate__form{padding:24px 32px 20px}
  .gate__submit{margin-top:24px}
  .gate__row{margin-top:20px}
}

/* 窄屏：面板占满宽度，延伸线保留，装饰收紧 */
@media (max-width:1180px){
  .gate__vrules--l::after,.gate__vrules--r::after{display:none} /* 空间不够时先收掉外侧的点线 */
}
@media (max-width:900px){
  .gate__vrules{display:none} /* 面板贴边后标注线没有立足之地 */
  /* 平板/窄窗（iPad 纵向主区间）：卡片从桌面档 460px 放宽到 520px，
     触屏上输入与按钮的有效宽度更大；再窄由 92vw 兜底。
     手机档（≤560，声明在其后）仍覆盖回 320px */
  .gate__panel{width:min(520px,92vw)}
}
@media (max-width:560px){
  /* 手机：卡片升到屏高的 60%（svh = 扣掉浏览器工具栏的可见视口，老引擎退回 vh），
     由 .gate 的 flex 保持屏内居中。表单在卡内垂直居中：::before/::after 平分
     剩余空间，内容超高时 auto 边距归零、自然顶对齐 —— 不会像
     justify-content:center 那样把上沿裁成不可滚动的死区（横屏短机型会走到） */
  .gate{padding:12px 10px}
  .gate__tag--r,.gate__mark,.gate__ticks,.gate__foot{display:none}
  .gate__panel{width:min(320px,88vw)}
  .gate__card{min-height:60vh;min-height:60svh;display:flex;flex-direction:column}
  .gate__bar{padding:8px 14px;font-size:9.5px}
  .gate__form{flex:1 1 auto;padding:14px 14px 12px}
  .gate__form::before{content:'';display:block;margin-top:auto}
  .gate__form::after{content:'';display:block;margin-bottom:auto}
  .gate__no{margin-bottom:10px;padding-bottom:8px;font-size:9.5px}
  .gate__welcome{margin-bottom:3px;font-size:20px}
  .gate__sub{margin-bottom:16px;font-size:11.5px;line-height:1.45}
  .gate__label{font-size:10.5px}
  /* iOS 聚焦字号 <16px 的输入框会自动放大整页，字号保持 16px，
     靠上下内边距把输入条压矮 */
  .gate__input{padding:12px 0 11px;font-size:16px}
  .gate__show{font-size:10.5px}
  .gate__submit{margin-top:12px;padding:12px 0;font-size:12px}
  .gate__err{margin-top:8px;font-size:11.5px}
  /* 手机上会话面板整块收起：它只是补充信息，却占掉约 120px */
  .gate__session{display:none}
  .gate__row{margin-top:14px;padding-top:14px}
}
/* 触屏档（平板/手机统一 pointer:coarse），置于断点之后以覆盖手机档的紧凑值。
   宽度档位上平板已随桌面排版（xiaji-home 的平板处理同样只是收装饰线），
   真正要单独适配的是触屏三件事：
   ① 输入字号保 16px：iPad Safari 聚焦 <16px 的输入框同样会放大整页，不止手机
   ② 「显示」与「刷新页面」触达面积加到 ~44px（Apple HIG 最小触达目标）
   ③ touch-action:manipulation 去掉双击缩放判定，登录页点按零延迟 */
@media (pointer:coarse){
  .gate__form{touch-action:manipulation}
  .gate__input{font-size:16px}
  .gate__show{font-size:12px;padding:12px 4px 12px 14px}
  .gate__submit{padding:15px 0}
  .gate__row a{display:inline-block;padding:10px 0}
}

/* 按钮：悬停时黑色自左填满 --------------------------------------------- */
.btn{position:relative;display:inline-flex;align-items:center;justify-content:center;height:44px;
  padding:0 26px;border:1px solid var(--line);border-radius:999px;background:var(--paper);
  color:var(--ink);font-size:13.5px;white-space:nowrap;overflow:hidden;cursor:pointer;
  transition:color .45s var(--ease)}
.btn>span{position:relative;z-index:1}
.btn::before{content:'';position:absolute;inset:0;z-index:0;background:var(--ink);
  transform:translateX(-101%);transition:transform .55s var(--ease)}
.btn:hover::before,.btn:focus-visible::before{transform:translateX(0)}
.btn:hover,.btn:focus-visible{color:var(--paper)}
.btn--solid{background:var(--ink);color:var(--paper)}
.btn--solid::before{background:var(--paper)}
.btn--solid:hover,.btn--solid:focus-visible{color:var(--ink)}

/* 首屏数据带 ------------------------------------------------------------ */
.hero{padding:clamp(30px,4.4vw,64px) 0 clamp(24px,3vw,44px)}
.hero__lead{color:var(--muted);padding-bottom:16px;border-bottom:1px solid var(--line)}
.hero__grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(216px,1fr));
  gap:0 clamp(18px,2.4vw,44px);margin-top:clamp(18px,2.6vw,34px)}
.stat{padding:16px 0;border-bottom:1px solid var(--line-soft)}
.stat__k{color:var(--muted);margin-bottom:8px}
.stat__v{font-family:var(--mono);font-size:clamp(19px,2.5vw,29px);font-weight:500;
  letter-spacing:-.01em;line-height:1.15;word-break:break-all}
.stat__x{color:var(--muted);font-size:12px;margin-top:6px}

/* 章节标题 -------------------------------------------------------------- */
.sec{margin:clamp(34px,4.6vw,66px) 0 0}
.sec-head{display:flex;align-items:baseline;gap:16px;padding-bottom:14px;
  border-bottom:1px solid var(--line);margin-bottom:clamp(20px,2.6vw,34px)}
.sec-head__num{color:var(--muted)}
.sec-head__title{font-size:clamp(19px,2vw,26px);font-weight:600;letter-spacing:-.015em;line-height:1.1}
.sec-head__en{margin-left:auto;color:var(--muted);white-space:nowrap}
.sec__grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:clamp(14px,1.8vw,24px)}

/* 面板：1px 描边、无圆角、表头等宽大写 --------------------------------- */
.panel{border:1px solid var(--line);background:var(--paper);display:flex;flex-direction:column}
.panel__hd{display:flex;align-items:center;gap:10px;padding:11px 16px;color:var(--ink);
  border-bottom:1px solid var(--line);background:var(--paper-2)}
.panel__hd em{margin-left:auto;font-style:normal;color:var(--muted)}
.panel__bd{padding:6px 16px 14px}
.row{display:flex;align-items:baseline;justify-content:space-between;gap:16px;
  padding:9px 0;border-bottom:1px solid var(--line-soft)}
.row:last-child{border-bottom:0}
.row__k{color:var(--ink-soft);font-size:13.5px}
.row__v{font-family:var(--mono);font-size:13px;text-align:right;word-break:break-all}
.row__v--muted{color:var(--muted)}
.row--stack{display:block}
.row--stack .row__v{text-align:left;margin-top:4px;color:var(--muted);font-size:11.5px}

/* 状态标记：黑白两色表达，不用红绿 ------------------------------------- */
.chip{display:inline-flex;align-items:center;border:1px solid var(--line);border-radius:999px;
  padding:1px 9px;font-family:var(--mono);font-size:10.5px;letter-spacing:.1em;text-transform:uppercase;
  white-space:nowrap}
.chip--ink{background:var(--ink);color:var(--paper)}
.chip--hatch{background-image:repeating-linear-gradient(45deg,var(--ink) 0 1px,transparent 1px 4px)}
.chip--alert{color:var(--alert);border-color:var(--alert)}
.chip--muted{color:var(--muted);border-color:var(--line-soft)}
.srow{font-size:12px}
.ctools{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin:4px 0 8px}
.cnav{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 12px}
.cbtn{font-family:var(--mono);font-size:10px;letter-spacing:.06em;cursor:pointer;
  background:var(--white);border:1px solid var(--line-soft);color:var(--muted);
  padding:6px 10px}
.cbtn:hover{color:var(--ink);border-color:var(--line)}
.cbtn.is-on{background:var(--ink);color:var(--paper);border-color:var(--ink)}
.cbtn__off{color:var(--alert);margin-left:5px;font-weight:700}
.sgrp-h{font-size:10px;letter-spacing:.1em;color:var(--muted);
  text-transform:uppercase;padding:8px 0 2px}
.is-locked{opacity:.42;filter:grayscale(1)}
.view--enter{animation:view-in .24s ease-out}
@keyframes view-in{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
.toast-wrap{position:fixed;right:18px;bottom:18px;display:flex;flex-direction:column;
  gap:8px;z-index:99;pointer-events:none}
.toast{font-family:var(--mono);font-size:11px;letter-spacing:.04em;background:var(--ink);
  color:var(--paper);padding:10px 14px;border:1px solid var(--ink);
  box-shadow:4px 4px 0 var(--line);max-width:min(460px,80vw);
  animation:toast-in .2s ease-out;transition:opacity .22s,transform .22s}
.toast--ok{background:var(--ink);color:var(--paper);border-color:var(--ink)}
.toast--err{background:var(--paper);color:var(--alert);border-color:var(--alert)}
.toast--out{opacity:0;transform:translateY(8px)}
.srow--flash{animation:row-flash 1.5s ease-out}
@keyframes row-flash{0%{background:var(--paper-2);box-shadow:inset 0 0 0 2px var(--ink)}
  65%{background:var(--paper-2);box-shadow:inset 0 0 0 2px var(--ink)}
  100%{background:transparent;box-shadow:none}}
.btn--busy{opacity:.5;pointer-events:none}
.modal-mask{position:fixed;inset:0;background:rgba(20,20,20,.38);display:flex;
  align-items:center;justify-content:center;z-index:100}
.modal{background:var(--paper);border:1px solid var(--ink);width:min(560px,92vw);
  max-height:86vh;display:flex;flex-direction:column;box-shadow:8px 8px 0 var(--line)}
.modal__hd{padding:12px 16px;border-bottom:1px solid var(--line);font-size:11px;
  letter-spacing:.08em}
.modal__bd{padding:14px 16px;overflow:auto}
.modal__ft{display:flex;justify-content:flex-end;gap:8px;padding:12px 16px;
  border-top:1px solid var(--line)}
.mfield{margin-bottom:12px}
.mfield__label{display:block;font-size:10px;letter-spacing:.1em;color:var(--muted);
  margin-bottom:4px}
.mfield__input,.mfield__sel{width:100%;font-family:var(--mono);font-size:12px;
  padding:8px 10px;border:1px solid var(--line-soft);background:var(--white);
  color:var(--ink);box-sizing:border-box}
.mfield__hint{color:var(--muted);font-size:11px;margin-top:4px}

/* 主动联系：两列参数网格 + 多行输入 ------------------------------------- */
.grid2{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));
  gap:0 18px;align-items:start}
.grid2 .mfield{margin-bottom:10px}
.grid2 .ta{width:100%;font-family:var(--mono);font-size:12px;padding:8px 10px;
  border:1px solid var(--line-soft);background:var(--white);color:var(--ink);
  box-sizing:border-box;resize:vertical}
.grid2 .fld{width:100%;font-family:var(--mono);font-size:12px;padding:8px 10px;
  border:1px solid var(--line-soft);background:var(--white);color:var(--ink);
  box-sizing:border-box}
.actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:14px}
.hint{color:var(--muted);font-size:12px;line-height:1.7}

/* 进度：8px 描边条 ------------------------------------------------------ */
.bar{position:relative;height:8px;border:1px solid var(--line);margin-top:10px;overflow:hidden}
.bar i{display:block;height:100%;background:var(--ink);transition:width .9s var(--ease)}
.bar.is-over i{background-image:repeating-linear-gradient(45deg,var(--ink) 0 1px,transparent 1px 4px)}

/* 表格：细线、行悬停 ---------------------------------------------------- */
.tbl{width:100%;border-collapse:collapse;font-size:12.5px}
.tbl th{font-family:var(--mono);font-size:10.5px;letter-spacing:.12em;text-transform:uppercase;
  color:var(--muted);font-weight:400;text-align:left;padding:8px 8px 8px 0;border-bottom:1px solid var(--line)}
.tbl td{padding:9px 8px 9px 0;border-bottom:1px solid var(--line-soft);
  font-family:var(--mono);font-size:12px;vertical-align:top}
.tbl tr:last-child td{border-bottom:0}
.tbl tbody tr{transition:background-color .35s var(--ease)}
.tbl tbody tr:hover{background:rgba(17,17,17,.028)}
.tbl .num{text-align:right;white-space:nowrap}
.tbl .kind{font-family:var(--sans);font-size:13px}

/* 事件流 ---------------------------------------------------------------- */
.ev{color:var(--muted);font-size:11.5px;font-family:var(--mono);
  max-width:340px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}

/* 错误块 ---------------------------------------------------------------- */
.errs{color:var(--alert);font-family:var(--mono);font-size:11.5px;letter-spacing:.04em;white-space:pre-wrap}
.foot{padding:clamp(26px,3.4vw,48px) 0 clamp(34px,5vw,72px);color:var(--muted);
  border-top:1px solid var(--line);margin-top:clamp(34px,4.6vw,66px)}

@media (max-width:1024px){
  .tabs{flex-wrap:wrap}
  .sec__grid{grid-template-columns:repeat(auto-fit,minmax(280px,1fr))}
}
@media (max-width:640px){
  .hdr__sub{display:none}
  .btn.back-btn{display:inline-flex;margin:0 0 14px;text-decoration:none}
  /* 手机 header 三列要塞下品牌/状态/退出：字号随视口收，品牌名不换行
     （390px 下原来 "AGENT-DEMO" 被挤成两行、状态与按钮互相顶着） */
  .hdr__in{gap:8px}
  .hdr__brand{gap:8px;flex:0 1 auto}
  .hdr__name{font-size:clamp(11px,3.2vw,12px);letter-spacing:.1em;white-space:nowrap}
  .hdr__right{font-size:clamp(10px,2.9vw,11px);letter-spacing:.02em}
  #logoutBtn{height:40px;padding:0 12px}
  .sec-head__en{display:none}
  .hero__grid{grid-template-columns:1fr 1fr}
  /* 手机：单列 + 堆叠 + 触摸友好 */
  .sec__grid{grid-template-columns:1fr}
  .tabs{flex-wrap:wrap;gap:6px}
  .tab{flex:1 1 auto;text-align:center;padding:11px 10px}
  .row{flex-direction:column;align-items:flex-start;gap:3px}
  .row__v{text-align:left;word-break:break-word}
  .wrow{flex-direction:column;align-items:stretch;gap:10px}
  .wk{width:100%}
  .panel__hd{flex-wrap:wrap;padding:10px 12px}
  .modal{width:100%;max-width:100%;max-height:100%;border:0;box-shadow:none}
  .modal__bd{overflow-y:auto;-webkit-overflow-scrolling:touch;flex:1 1 auto}
  .modal__ft{flex-wrap:wrap}
  .wrow>span:last-child{align-self:flex-end}
  .mfield__input,.mfield__sel,.inp{width:100%;min-height:44px;box-sizing:border-box}
  .toast-wrap{left:12px;right:12px;bottom:12px;align-items:stretch}
  .toast{max-width:100%}
  .logbar{flex-direction:column;align-items:stretch}
  .logbar .inp{width:100%}
  .ctools{flex-direction:column;align-items:stretch}
}
@media (max-width:360px){
  /* 极窄屏（320px）三列仍会互相贴住：状态行让位，页面内「协议端」卡片仍可见在线状态 */
  .hdr__right{display:none}
  #logoutBtn{padding:0 10px}
}
@media (prefers-reduced-motion:reduce){
  *,*::before,*::after{animation-duration:.001ms!important;transition-duration:.001ms!important}
}
</style>
</head>
<body>

<header class="hdr">
  <div class="wrap hdr__in">
    <div class="hdr__brand">
      <span class="hdr__mark">&#9670;</span>
      <span class="hdr__name">AGENT-DEMO</span>
      <span class="mono hdr__sub">CONTROL / OVERVIEW · SETTINGS</span>
    </div>
    <div class="hdr__right mono" id="hdrStatus">&mdash;</div>
    <button class="btn" id="logoutBtn" onclick="logout()" hidden><span>退出</span></button>
  </div>
</header>
<div class="hatch"></div>

<!-- 登录门：全屏面板 + 四角准星 + 侧刻度尺 + 延伸线（对位标记语言，版式参照 xiaji-home） -->
<div id="login" class="gate">
  <div class="gate__tag mono">&#9679; AGENT-DEMO</div>
  <div class="gate__tag gate__tag--r mono">PRIVATE AREA &middot; 内部</div>
  <span class="gate__foot mono">QQ BOT AGENT &middot; CONTROL</span>
  <span class="gate__foot gate__foot--r mono">&#9679; SECURED &middot; TOKEN 认证</span>

  <!-- 四角十字准星 + 屏幕两侧刻度尺 -->
  <i class="gate__mark gate__mark--tl" aria-hidden="true"></i>
  <i class="gate__mark gate__mark--tr" aria-hidden="true"></i>
  <i class="gate__mark gate__mark--bl" aria-hidden="true"></i>
  <i class="gate__mark gate__mark--br" aria-hidden="true"></i>
  <i class="gate__ticks gate__ticks--l" aria-hidden="true"></i>
  <i class="gate__ticks gate__ticks--r" aria-hidden="true"></i>

  <!-- 面板：卡片边框向上下左右延伸至屏幕边缘（线条主题） -->
  <section class="gate__panel">
    <i class="gate__vrules gate__vrules--l" aria-hidden="true"></i>
    <i class="gate__vrules gate__vrules--r" aria-hidden="true"></i>
    <i class="gate__rule gate__rule--t" aria-hidden="true"></i>
    <i class="gate__rule gate__rule--b" aria-hidden="true"></i>
    <i class="gate__rule gate__rule--l" aria-hidden="true"></i>
    <i class="gate__rule gate__rule--r" aria-hidden="true"></i>

    <div class="gate__card">
      <form class="gate__form" onsubmit="return save(event)">
        <header class="gate__bar mono">
          <span>agent-demo 总览</span>
          <span>CONTROL &middot; 只读</span>
        </header>

        <div class="gate__no mono">
          <span>01 &middot; AUTH</span>
          <span>TOKEN + 2FA 登录</span>
        </div>

        <h1 class="gate__welcome">欢迎回来</h1>
        <p class="gate__sub">输入访问 token 与 2FA 验证码，进入控制台。登录后本次会话内编辑无需再次验证。</p>

        <div class="gate__labelrow">
          <label class="gate__label mono" for="tok">访问令牌</label>
          <span class="gate__labelen mono">TOKEN</span>
        </div>
        <div class="gate__field" id="gateField" onanimationend="gateErrorEnd()">
          <input id="tok" class="gate__input" type="password" placeholder="输入访问 token"
            autocomplete="off" spellcheck="false" autofocus
            oninput="gateInput()" onkeydown="gateCaps(event)" onkeyup="gateCaps(event)" onblur="gateCapsOff()">
          <button type="button" class="gate__show mono" id="gateShow" onclick="toggleShow()">显示</button>
          <i class="gate__caret" aria-hidden="true"></i>
        </div>
        <p class="gate__caps mono" id="gateCapsWarn" role="status" hidden>&#9888; CAPS LOCK &middot; 大写锁定已开启</p>

        <div class="gate__labelrow" style="margin-top:18px">
          <label class="gate__label mono" for="totp">2FA 验证码</label>
          <span class="gate__labelen mono">2FA</span>
        </div>
        <div class="gate__field">
          <input id="totp" class="gate__input" type="text" inputmode="numeric" maxlength="6"
            placeholder="6 位滚动码" autocomplete="one-time-code" spellcheck="false"
            oninput="gateInput()">
        </div>
        <p class="gate__caps mono">开启写面（AGENT_WEB_WRITE=1）时必填 &middot; 私聊 bot 发「/2fa」获取 &middot; 只读部署可留空</p>
        <div id="lerr" class="gate__err" role="alert"></div>

        <button class="gate__submit" id="gateSubmit" type="submit" disabled>进入控制台</button>

        <!-- 会话信息面板：左会话 · 右认证 —— 纵向贯穿线锚定在面板顶线 -->
        <div class="gate__session">
          <div class="gate__sesscol">
            <span class="gate__sesskey mono">SESSION &middot; 本次会话</span>
            <span class="gate__sessval mono">标签页内存 &middot; 关闭即失效</span>
            <span class="gate__sesskey mono">上次校验</span>
            <span class="gate__sessval mono" id="gateLastCheck">&mdash;</span>
          </div>
          <div class="gate__sesscol">
            <span class="gate__sesskey mono">AUTH &middot; 认证方式</span>
            <span class="gate__sessval mono">登录签发会话 &middot; Bearer 头</span>
            <span class="gate__sesskey mono">2FA</span>
            <span class="gate__sessval mono">仅登录时一次 &middot; 编辑免重复验证</span>
          </div>
        </div>

        <div class="gate__row mono">
          <a href="#" onclick="location.reload();return false">刷新页面</a>
          <span>仅限管理员使用</span>
        </div>
      </form>
    </div>
  </section>
</div>

<main id="app" class="wrap" hidden>
  <div class="tabs mono" role="tablist">
    <button id="tabOverview" class="tab is-on" onclick="setView('overview')">总览</button>
    <button id="tabSettings" class="tab" onclick="setView('settings')">设置</button>
    <button id="tabModel" class="tab" onclick="setView('model')">模型</button>
    <button id="tabPersona" class="tab" onclick="setView('persona')">人格</button>
    <button id="tabMemory" class="tab" onclick="setView('memory')">记忆</button>
    <button id="tabBackup" class="tab" onclick="setView('backup')">备份</button>
    <button id="tabStats" class="tab" onclick="setView('stats')">群统计</button>
    <button id="tabNudge" class="tab" onclick="setView('nudge')">主动</button>
    <button id="tabCron" class="tab" onclick="setView('cron')">定时</button>
    <button id="tabLogs" class="tab" onclick="setView('logs')">日志</button>
  </div>
  <a id="backBtn" href="#" onclick="setView('overview');return false" class="btn back-btn"><span>&larr; 返回主页</span></a>
  <div id="overviewView">
  <section class="hero">
    <div class="mono hero__lead">LIVE STATUS</div>
    <div class="hero__grid" id="hero"></div>
  </section>
  <div class="hatch"></div>
  <div id="sections"></div>
  </div>
  <div id="settingsView" hidden></div>
  <div id="modelView" hidden></div>
  <div id="personaView" hidden></div>
  <div id="memoryView" hidden><div id="nebOut"></div></div>
  <div id="backupView" hidden></div>
  <div id="statsView" hidden><div id="statsOut"></div></div>
  <div id="nudgeView" hidden><div id="nudgeOut"></div></div>
  <div id="cronView" hidden><div id="cronOut"></div></div>
  <div id="logsView" hidden>
    <div class="logbar">
      <select id="logFile" class="sel" onchange="logReset()"></select>
      <select id="logLevel" class="sel" onchange="logReset()">
        <option value="">全部级别</option>
        <option value="WARNING">WARNING</option>
        <option value="ERROR">ERROR</option>
        <option value="CRITICAL">CRITICAL</option>
        <option value="INFO">INFO</option>
        <option value="DEBUG">DEBUG</option>
      </select>
      <input id="logModule" class="inp mono" placeholder="模块前缀（如 agentcore.llm）" spellcheck="false" onchange="logReset()">
      <input id="logGrep" class="inp mono" placeholder="关键字（原文子串）" spellcheck="false" onchange="logReset()">
      <label class="logauto mono"><input type="checkbox" id="logAuto"> 自动刷新</label>
      <button class="btn" onclick="logReset()"><span>刷新</span></button>
      <button class="btn" onclick="logDownload()"><span>下载</span></button>
    </div>
    <div class="logmeta mono" id="logMeta">&mdash;</div>
    <div id="logOut" class="logpre mono"></div>
  </div>
  <div class="foot mono">总览只读 &middot; 设置写入需显式开启 &middot; 每 5s 刷新 &middot; <span id="ts">&mdash;</span></div>
</main>

<script>
const KEY = "agent_web_token";
function tok() { return sessionStorage.getItem(KEY) || ""; }
function gateErr(msg) { document.getElementById("lerr").textContent = msg || ""; }
/* token 不对：输入条抖一下、底线变红（gate__field--error 挂上后由 animationend 摘掉） */
function gateShake() {
  const f = document.getElementById("gateField");
  f.classList.remove("gate__field--error");
  void f.offsetWidth; // 重排以重启动画
  f.classList.add("gate__field--error");
}
function gateErrorEnd() { document.getElementById("gateField").classList.remove("gate__field--error"); }
/* 大写锁定警告：token 区分大小写，开着大小写锁输入必错 */
function gateCaps(e) {
  const on = typeof e.getModifierState === "function" && e.getModifierState("CapsLock");
  document.getElementById("gateCapsWarn").hidden = !on;
}
function gateCapsOff() { document.getElementById("gateCapsWarn").hidden = true; }
function toggleShow() {
  const inp = document.getElementById("tok");
  const show = inp.type === "password";
  inp.type = show ? "text" : "password";
  document.getElementById("gateShow").textContent = show ? "隐藏" : "显示";
}
function gateInput() {
  document.getElementById("gateSubmit").disabled = !document.getElementById("tok").value.trim();
}
const LOGIN_ERRORS = {
  "totp_required": "需要 2FA 验证码：私聊 bot 发「/2fa」获取 6 位滚动码。",
  "totp_invalid": "2FA 验证码不正确，请私聊 bot 发「/2fa」重新获取。",
  "too_many_attempts": "尝试次数过多，已锁定 15 分钟，稍后再试。",
};
let gateBusy = false;
async function save(ev) {
  if (ev) ev.preventDefault();
  if (gateBusy) return false;
  const t = document.getElementById("tok").value.trim();
  if (!t) { gateErr("请输入访问 token。"); gateShake(); return false; }
  gateBusy = true;
  const btn = document.getElementById("gateSubmit");
  const label = btn.textContent;
  btn.disabled = true;
  btn.textContent = "验证中…";
  sessionStorage.removeItem(KEY); // 清旧会话，避免半失效凭证残留
  try {
    // 登录 = token（头）+ 2FA（体）→ 服务端签发会话凭证；之后所有请求
    // 都带它。原始 token 不落 sessionStorage：登录后它就完成了使命。
    const r = await fetch("api/login", {
      method: "POST",
      headers: { "Content-Type": "application/json", "Authorization": "Bearer " + t },
      body: JSON.stringify({ totp_code: document.getElementById("totp").value.trim() }),
    });
    if (r.status !== 200) {
      const d = await r.json().catch(() => ({ detail: "" }));
      const detail = String((d && d.detail) || "");
      if (r.status === 403) gateErr("来源 IP 不在允许列表内。");
      else if (detail === "invalid token") gateErr("token 不正确。");
      else gateErr(LOGIN_ERRORS[detail] || ("登录失败：" + (detail || r.status)));
      gateShake();
      const codeInp = document.getElementById("totp");
      if (detail === "totp_required" || detail === "totp_invalid") codeInp.focus();
      else document.getElementById("tok").focus();
      return false;
    }
    const d = await r.json();
    sessionStorage.setItem(KEY, d.session);
    await load();
  } finally {
    gateBusy = false;
    btn.disabled = false;
    btn.textContent = label;
    gateInput(); // 与输入框当前内容对齐
  }
  // load() 失败时登录门仍可见：抖一下提示，焦点放回输入框并全选方便重输
  if (!document.getElementById("login").hidden) {
    gateShake();
    const inp = document.getElementById("tok");
    inp.focus();
    inp.select();
  }
  return false;
}
function logout() {
  // 服务端会话即时作废（fire-and-forget）：只清本地的话，标签页还开着时
  // 旧凭证被偷仍可用到 TTL。
  const s = tok();
  if (s) fetch("api/logout", { method: "POST", headers: { "Authorization": "Bearer " + s } }).catch(() => {});
  sessionStorage.removeItem(KEY);
  setView("overview"); // 从任意标签退出都回到总览，避免再登录时 load 停在日志视图的「不取数」分支
  document.getElementById("login").hidden = false;
  document.getElementById("app").hidden = true;
  document.getElementById("logoutBtn").hidden = true;
  const t = document.getElementById("tok");
  t.value = "";
  t.type = "password";
  document.getElementById("gateShow").textContent = "显示";
  document.getElementById("totp").value = "";
  document.getElementById("gateSubmit").disabled = true;
  document.getElementById("gateCapsWarn").hidden = true;
  document.getElementById("gateField").classList.remove("gate__field--error");
  gateErr("");
  t.focus();
}
// 支持 #token=xxx：fragment 不会发给服务器（不进反代/访问日志，比 ?token= 安全）。
// 2026-10-31 起只作**预填**：登录还要 2FA 码，token 单独进不了后台；读到手
// 就从地址栏抹掉，避免 token 留在历史/截屏里。
(function () {
  const m = location.hash.match(/token=([^&]+)/);
  if (m) {
    document.getElementById("tok").value = decodeURIComponent(m[1]);
    history.replaceState(null, "", location.pathname + location.search);
    gateInput();
    document.getElementById("totp").focus();
  }
})();

function esc(s) {
  return String(s).replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}
function num(n) { return (n === null || n === undefined) ? "—" : Number(n).toLocaleString(); }
function pct(a, b) { return (b > 0) ? Math.min(100, Math.round(a / b * 100)) : 0; }
function row(k, v, cls) {
  return '<div class="row"><span class="row__k">' + k + '</span><span class="row__v ' + (cls || "") + '">' + v + "</span></div>";
}
function chip(t, kind) { return '<span class="chip ' + (kind || "") + '">' + t + "</span>"; }
function panel(label, note, inner) {
  return '<div class="panel"><div class="panel__hd mono">' + label +
    (note ? "<em>" + esc(note) + "</em>" : "") + '</div><div class="panel__bd">' + inner + "</div></div>";
}
function secHead(n, title, en) {
  return '<div class="sec-head"><span class="mono sec-head__num">' + n + '</span>' +
    '<span class="sec-head__title">' + title + '</span>' +
    '<span class="mono sec-head__en">' + en + "</span></div>";
}
function stat(k, v, x) {
  return '<div class="stat"><div class="mono stat__k">' + k +
    '</div><div class="stat__v">' + v + "</div>" + (x ? '<div class="stat__x">' + x + "</div>" : "") + "</div>";
}

let view = "overview";
let lastSettings = null;
function setView(v) {
  view = v;
  const tabs = [["overview", "Overview", "overviewView"], ["settings", "Settings", "settingsView"], ["model", "Model", "modelView"], ["persona", "Persona", "personaView"], ["memory", "Memory", "memoryView"], ["backup", "Backup", "backupView"], ["stats", "Stats", "statsView"], ["nudge", "Nudge", "nudgeView"], ["cron", "Cron", "cronView"], ["logs", "Logs", "logsView"]];
  let target = null;
  for (const [key, tab, div] of tabs) {
    document.getElementById("tab" + tab).classList.toggle("is-on", v === key);
    const pane = document.getElementById(div);
    pane.hidden = v !== key;
    if (v === key) target = pane;
  }
  if (target) {
    target.classList.remove("view--enter");
    void target.offsetWidth; // 重排以重启动画
    target.classList.add("view--enter");
    setTimeout(() => target.classList.remove("view--enter"), 300);
  }
  if (v === "logs") logState.dirty = true; // 进入日志视图强制首刷
  if (v === "memory") nebState.dirty = true; // 星云只在进入/手刷时取数
  load();
}

// 在途互斥：5s 轮询不等上一次 fetch，响应 >5s 时两个增量请求会带同一游标、
// 同批行追加两次（REVIEW-3ce6e0a..de09478 L2）。手动刷新撞上在途轮询时跳过
// 本次（下个 tick 自带新游标，最多晚 5s）。
let logInFlight = false;
async function load() {
  if (view === "logs") {
    if (logInFlight) return;
    logInFlight = true;
  }
  try {
    await doLoad();
  } finally {
    logInFlight = false;
  }
}
async function doLoad() {
  // 日志视图：自动刷新关闭时轮询不取数也不推进游标（手动刷新置 dirty）
  if (view === "logs" && !document.getElementById("logAuto").checked && !logState.dirty) return;
  logState.dirty = false;
  // 记忆星云同理：只在进入视图/手动刷新时取数，不跟 5s 轮询（它是观赏图，不是状态面）
  if (view === "memory" && !nebState.dirty) return;
  nebState.dirty = false;
  let d;
  try {
    const url = view === "settings" || view === "model" ? "api/settings" : view === "persona" ? "api/personas" : view === "backup" ? "api/backup" : view === "nudge" ? "api/nudge" : view === "cron" ? "api/cron" : view === "logs" ? logUrl() : view === "stats" ? "api/group-stats" : view === "memory" ? "api/memory/nebula" + (nebState.force ? "?refresh=1" : "") : "api/overview";
    nebState.force = false;
    const r = await fetch(url, { headers: { "Authorization": "Bearer " + tok() } });
    if (r.status === 401 || r.status === 403) {
      // 没输过 token 的首访保持安静（401 是常态而非错误）；带 token 被拒才提示
      const had = Boolean(tok());
      document.getElementById("login").hidden = false;
      document.getElementById("app").hidden = true;
      document.getElementById("logoutBtn").hidden = true;
      gateErr(r.status === 403 ? "来源 IP 不在允许列表内。" : (had ? "会话已过期或失效，请重新登录。" : ""));
      return;
    }
    d = await r.json();
  } catch (e) {
    gateErr("请求失败：" + e);
    return;
  }
  document.getElementById("login").hidden = true;
  document.getElementById("app").hidden = false;
  document.getElementById("logoutBtn").hidden = false;
  const when = new Date(d.generated_at * 1000);
  document.getElementById("ts").textContent = when.toLocaleString();
  // 登录页的「上次校验」：成功一次记一次，退出/过期后回到登录页能看到
  document.getElementById("gateLastCheck").textContent = when.toLocaleTimeString();
  if (view === "settings") { renderSettings(d); return; }
  if (view === "model") { renderModelView(d); return; }
  if (view === "persona") { renderPersonaView(d); return; }
  if (view === "backup") { renderBackup(d); return; }
  if (view === "logs") { await renderLogs(d); return; }
  if (view === "stats") { renderStats(d); return; }
  if (view === "nudge") { renderNudge(d); return; }
  if (view === "cron") { renderCron(d); return; }
  if (view === "memory") { renderMemory(d); return; }

  const l = d.llm || {};
  const degraded = l.line === "fallback";
  const online = (d.bots || []).length > 0;
  document.getElementById("hdrStatus").innerHTML =
    '<span class="dot ' + (online ? "dot--on" : "dot--off") + '"></span>' +
    (online ? "ONLINE" : "OFFLINE") + " &nbsp;/&nbsp; " + when.toLocaleTimeString();

  /* ---- 首屏数据带 ---- */
  const b = d.budget || {}, t = (b.today || {}), h = b.history || {};
  const used = t.total || 0, cap = b.daily_tokens || 0;
  let hero = "";
  hero += stat("当前模型", esc(l.active || "—"),
    degraded ? chip("备用线路", "chip--hatch") : chip("主线路", "chip--ink"));
  hero += stat("今日对话", num(used) + ' <span class="mono" style="font-size:12px;color:var(--muted)">tok</span>',
    cap ? num(cap) + " 上限 · " + pct(used, cap) + "%" + (b.enforce ? " · 硬闸" : " · 软闸") : "未设上限");
  hero += stat("今日请求", num(t.chat_requests),
    b.cost_today === null || b.cost_today === undefined ? "未配单价" : "≈ " + Number(b.cost_today).toFixed(2) + " 元");
  hero += stat("协议端", online ? (d.bots || []).length + ' <span class="mono" style="font-size:12px;color:var(--muted)">个</span>' : "0",
    online ? "reverse-WS 已连接" : "reverse-WS 未连接");
  document.getElementById("hero").innerHTML = hero;

  /* ---- 01 运行状态 ---- */
  let s1 = "";
  s1 += panel("LLM 线路",
    degraded ? "DEGRADED" : "PRIMARY",
    row("当前生效", '<span class="mono">' + esc(l.active || "—") + "</span>") +
    row("线路", degraded ? chip("备用 · 主模型不可用", "chip--alert") : chip("主线路", "chip--ink")) +
    row("主模型", '<span class="mono">' + esc(l.primary || "—") + "</span>") +
    row("备用模型", l.fallback ? '<span class="mono">' + esc(l.fallback) + "</span>" : "未配置", "row__v--muted"));
  if (cap) {
    const p = pct(used, cap);
    s1 += panel("今日预算", p + "%",
      row("已用", num(used) + " / " + num(cap)) +
      row("闸门", b.enforce ? chip("硬闸 · 超限拦截", "chip--hatch") : "软闸 · 仅告警") +
      '<div class="bar' + (p >= 100 ? " is-over" : "") + '"><i style="width:' + p + '%"></i></div>');
  }
  s1 += panel("运行组件", null,
    row("记忆后端", '<span class="mono">' + esc(d.memory_backend || "未初始化") + "</span>") +
    row("默认人格", esc(d.persona_default || "（无）")) +
    row("已装 skill", num((d.skills || []).length)) +
    (d.flags ? row("群上下文", d.flags.group_context ? chip("开启", "chip--ink") : "关闭") +
      row("vision", d.flags.vision ? chip("开启", "chip--ink") : "关闭") : ""));
  s1 += panel("协议端", online ? "ONLINE" : "OFFLINE",
    online ? (d.bots || []).map(x => row("bot " + esc(x.self_id), chip("已连接", "chip--ink"))).join("")
      : row("状态", chip("未连接", "chip--alert")));

  /* ---- 02 用量 ---- */
  let s2 = "";
  s2 += panel("今日构成", t.date || null,
    row("prompt", num(t.prompt)) +
    row("completion", num(t.completion)) +
    row("合计", num(t.total)) +
    row("embedding", num(t.embedding_tokens) + " tok / " + num(t.embedding_requests) + " 次", "row__v--muted"));
  s2 += panel("历史累计",
    h.chat_requests ? num(h.chat_requests) + " 次请求" : null,
    row("对话 token", num(h.total)) +
    row("prompt / completion", num(h.prompt) + " / " + num(h.completion)) +
    row("embedding token", num(h.embedding_tokens), "row__v--muted"));
  const models = Object.entries(t.by_model || {})
    .sort((a, c) => (c[1].prompt + c[1].completion) - (a[1].prompt + a[1].completion));
  s2 += panel("今日按模型", models.length ? models.length + " 个" : null,
    models.length
      ? '<table class="tbl"><thead><tr><th>model</th><th class="num">prompt</th>' +
        '<th class="num">completion</th><th class="num">req</th></tr></thead><tbody>' +
        models.map(([m, v]) => "<tr><td>" + esc(m) + '</td><td class="num">' + num(v.prompt) +
          '</td><td class="num">' + num(v.completion) + '</td><td class="num">' + num(v.requests) +
          "</td></tr>").join("") + "</tbody></table>"
      : '<div class="row row__v--muted">今日暂无调用</div>');
  const routes = Object.entries(t.by_route || {})
    .sort((a, c) => (c[1].prompt + c[1].completion) - (a[1].prompt + a[1].completion)).slice(0, 8);
  s2 += panel("今日按路由", routes.length ? "TOP " + routes.length : null,
    routes.length
      ? '<table class="tbl"><thead><tr><th>route</th><th class="num">tok</th>' +
        '<th class="num">req</th></tr></thead><tbody>' +
        routes.map(([k, v]) => "<tr><td>" + esc(k) + '</td><td class="num">' +
          num(v.prompt + v.completion) + '</td><td class="num">' + num(v.requests) +
          "</td></tr>").join("") + "</tbody></table>"
      : '<div class="row row__v--muted">今日暂无调用</div>');

  /* ---- 03 知识库 ---- */
  let s3 = "";
  if (d.kb) {
    const ks = d.kb.stats || {}, kd = d.kb.describe || {};
    s3 += panel("知识库", kd.enabled ? "ENABLED" : "DISABLED",
      row("状态", kd.enabled ? chip("启用", "chip--ink") : "关闭") +
      row("chunks", num(ks.chunks)) +
      row("来源数", num(ks.sources)) +
      row("top_k / 阈值", num(kd.top_k) + " / " + (kd.threshold === null || kd.threshold === undefined ? "—" : kd.threshold)) +
      row("向量", kd.embedding === "on" ? chip("开启", "chip--ink") : "关闭") +
      row("蒸馏 cron", '<span class="mono">' + esc(kd.digest_cron || "—") + "</span>", "row__v--muted"));
  } else {
    s3 += panel("知识库", null, '<div class="row row__v--muted">未初始化</div>');
  }
  const skills = d.skills || [];
  const pub = skills.filter(s => s.permission === "public").length;
  s3 += panel("已注册 skill", skills.length + " 个",
    row("public", num(pub)) +
    row("非 public", num(skills.length - pub)) +
    row("清单", skills.map(s => '<span class="mono">' + esc(s.name) + "</span>").join(" &middot; "), "row--stack"));

  /* ---- 04 事件 ---- */
  const evs = d.recent_events || [];
  let s4 = panel("最近事件", evs.length ? evs.length + " 条" : null,
    evs.length
      ? '<table class="tbl"><thead><tr><th>time</th><th>kind</th><th>detail</th></tr></thead><tbody>' +
        evs.map(e => {
          const detail = Object.fromEntries(Object.entries(e).filter(([k]) => k !== "ts" && k !== "kind"));
          return "<tr><td>" + new Date(e.ts * 1000).toLocaleTimeString() + "</td>" +
            '<td class="kind">' + esc(e.kind) + "</td>" +
            '<td><div class="ev" title="' + esc(JSON.stringify(detail)) + '">' +
            esc(JSON.stringify(detail)) + "</div></td></tr>";
        }).join("") + "</tbody></table>"
      : '<div class="row row__v--muted">暂无事件</div>');
  if (d.errors && d.errors.length) {
    s4 += panel("取数失败的部分", d.errors.length + " 项",
      '<div class="errs">' + d.errors.map(esc).join("\n") + "</div>");
  }

  /* ---- 05 待决定区（P4） ---- */
  /* 三类「发生了但没有结论」的事项：悬空投递 / 被预算拦下 / 没跑成的一次性任务。
     每类自己 try 不到了，区块置灰也不影响其他节。 */
  let s5 = "";
  {
    const p = d.pending;
    if (!p) {
      s5 += panel("待处理事项", null, '<div class="row row__v--muted">取数失败</div>');
    } else {
      /* ① 出站悬空投递：结果不确定 ⇒ 铁律绝不自动重发，列出来等人确认 */
      const oc = p.outbox_uncertain || [];
      s5 += panel("出站悬空投递", oc.length ? oc.length + " 条" : "无",
        oc.length
          ? '<table class="tbl"><thead><tr><th>time</th><th>target</th><th>ref</th><th>原因</th></tr></thead><tbody>' +
            oc.map(e => "<tr><td>" + new Date(e.ts * 1000).toLocaleString() + "</td><td>" +
              '<span class="mono">' + esc(e.target) + "</span></td><td>" + mono(e.ref) +
              "</td><td>" + esc(e.detail || "—") + "</td></tr>").join("") + "</tbody></table>" +
            '<div class="row row__v--muted">结果不确定，铁律是绝不自动重发；确认没送达请手动补发</div>'
          : '<div class="row row__v--muted">没有悬空的出站投递</div>');
      /* ② 被全局打扰预算拦下的主动投递：拦下不补发，只能等明天或调高上限 */
      const bb = p.budget_blocked;
      const bt = bb ? Object.entries(bb.targets || {}).sort((a, c) => c[1].total - a[1].total).slice(0, 8) : [];
      s5 += panel("被打扰预算拦下", bb ? (bt.length ? "上限 " + num(bb.limit) + " / 日" : "无") : null,
        !bb
          ? '<div class="row row__v--muted">取数失败</div>'
          : bt.length
            ? '<table class="tbl"><thead><tr><th>target</th><th class="num">合计</th><th>明细</th></tr></thead><tbody>' +
              bt.map(([t, v]) => "<tr><td>" + '<span class="mono">' + esc(t) + "</span></td>" +
                '<td class="num">' + num(v.total) + "</td><td>" +
                Object.entries(v).filter(([k]) => k !== "total").map(([k, n]) => esc(k) + " " + num(n)).join(" &middot; ") +
                "</td></tr>").join("") + "</tbody></table>" +
              '<div class="row row__v--muted">已拦下的主动投递不会补发；' + esc(bb.day || "") +
                " 上限 " + num(bb.limit) + "/日（AGENT_NOTIFY_DAILY_LIMIT，0 = 不限）</div>"
            : '<div class="row row__v--muted">今天没有被拦下的主动投递</div>');
      /* ③ 待处理的一次性 job：按 state.json 的 last_status 判定（跑成的不再挂榜） */
      const js = p.one_shot_jobs || [];
      s5 += panel("待处理的一次性任务", (p.one_shot_jobs_total || 0) ? p.one_shot_jobs_total + " 个" : "无",
        js.length
          ? '<table class="tbl"><thead><tr><th>id</th><th>目标</th><th>cron</th><th>下次</th><th>状态</th></tr></thead><tbody>' +
            js.map(j => "<tr><td>" + '<span class="mono">' + esc(j.id) + "</span></td><td>" +
              '<span class="mono">' + esc(j.to) + "</span></td><td>" + mono(j.cron) + "</td><td>" +
              (j.overdue ? chip("已过期", "chip--ink") : (j.next_run_at_ms ? new Date(j.next_run_at_ms).toLocaleString() : "—")) +
              "</td><td>" + esc(j.last_status || "—") + "</td></tr>").join("") + "</tbody></table>" +
            (p.one_shot_jobs_errors ? '<div class="errs">jobs.json 里有 ' + num(p.one_shot_jobs_errors) + " 条解析不过的条目，它们一条都不会跑</div>" : "")
          : '<div class="row row__v--muted">没有待处理的一次性任务</div>');
      if (p.errors && p.errors.length) {
        s5 += panel("取数失败的部分", p.errors.length + " 项",
          '<div class="errs">' + p.errors.map(esc).join("\n") + "</div>");
      }
    }
  }
  document.getElementById("sections").innerHTML =
    '<section class="sec">' + secHead("01", "运行状态", "RUNTIME") +
      '<div class="sec__grid">' + s1 + "</div></section>" +
    '<section class="sec">' + secHead("02", "用量与成本", "USAGE") +
      '<div class="sec__grid">' + s2 + "</div></section>" +
    '<section class="sec">' + secHead("03", "知识与技能", "KNOWLEDGE") +
      '<div class="sec__grid">' + s3 + "</div></section>" +
    '<section class="sec">' + secHead("04", "事件", "EVENTS") +
      '<div class="sec__grid">' + s4 + "</div></section>" +
    '<section class="sec">' + secHead("05", "待决定区", "PENDING") +
      '<div class="sec__grid">' + s5 + "</div></section>";
}
/* ---- 设置视图：只读展示当前生效配置；受控写入面板（D2-1）---- */
function mono(s) {
  return '<span class="mono">' + esc(s === null || s === undefined || s === "" ? "—" : s) + "</span>";
}
function boolRow(k, v) {
  if (v === null || v === undefined) return row(k, "—");
  return row(k, v ? chip("开启", "chip--ink") : "关闭");
}
let SETTINGS_INDEX = new Map();
function indexSettings(d) {
  const m = new Map();
  const put = items => (items || []).forEach(it => m.set(it.key, it));
  ((d.settings || {}).groups || []).forEach(g => put(g.items));
  ((d.config || {}).groups || []).forEach(g => put(g.items));
  SETTINGS_INDEX = m;
}
function fmtSetting(it) {
  const v = it.value;
  if (v === null || v === undefined) return it.default ? "（未设置，默认 " + it.default + "）" : "（未设置）";
  if (Array.isArray(v)) return v.length ? v.join(",") : "（空）";
  if (String(v) === "") return it.default ? "（空，默认 " + it.default + "）" : "（空）";
  return String(v);
}
function settingRow(it, cluster) {
  const isGate = cluster && cluster.gate_key === it.key;
  const locked = cluster && !cluster.enabled && !isGate;
  const eff = it.live ? chip("即时", "chip--ink") : chip("重启生效", "chip--hatch");
  const ro = it.legacy
    ? chip("已迁移", "chip--muted")
    : (it.writable ? "" : chip("只读", "chip--muted"));
  const btn = locked
    ? '<span class="row__v--muted" style="font-size:11px">簇已关闭</span>'
    : it.legacy
      ? '<span class="row__v--muted" style="font-size:11px">已迁移 → Providers</span>'
      : it.writable
        ? '<button class="btn" onclick="editKey(\'' + it.key + '\')"><span>编辑</span></button>'
        : '<span class="row__v--muted" style="font-size:11px">SSH</span>';
  const hay = (it.key + " " + (it.label || "") + " " + (it.description || "")).toLowerCase();
  const rowOpen = locked
    ? '<div class="wrow srow is-locked" data-k="'
    : '<div class="wrow srow" data-k="';
  return rowOpen + esc(hay) + '">' +
    '<span class="wk"><b>' + esc(it.label || it.key) + '</b> ' +
    '<span style="color:var(--muted)">' + esc(it.key) + '</span>' +
    '<span style="color:var(--muted);font-size:11px">' + esc(it.description || "") + '</span></span>' +
    '<span style="display:flex;gap:6px;align-items:center;flex-shrink:0">' + eff + ro +
    '<span class="mono" style="max-width:320px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">' + esc(fmtSetting(it)) + '</span>' +
    btn + '</span></div>';
}
function toast(msg, kind) {
  let wrap = document.getElementById("toasts");
  if (!wrap) {
    document.body.insertAdjacentHTML("beforeend", '<div id="toasts" class="toast-wrap"></div>');
    wrap = document.getElementById("toasts");
  }
  const el = document.createElement("div");
  el.className = "toast " + (kind === "err" ? "toast--err" : "toast--ok");
  el.textContent = String(msg);
  wrap.appendChild(el);
  setTimeout(() => {
    el.classList.add("toast--out");
    setTimeout(() => el.remove(), 240);
  }, 2800);
}
function flashRow(pid) {
  const el = document.querySelector('[data-pid="' + pid + '"]');
  if (!el) return;
  el.classList.add("srow--flash");
  setTimeout(() => el.classList.remove("srow--flash"), 1600);
}
function setBusy(btn, text) {
  if (!btn) return () => {};
  const html = btn.innerHTML;
  btn.classList.add("btn--busy");
  btn.innerHTML = "<span>" + text + "</span>";
  return () => {
    btn.classList.remove("btn--busy");
    btn.innerHTML = html;
  };
}
async function doPost(url, body) {
  const r = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json", "Authorization": "Bearer " + tok() },
    body: JSON.stringify(body),
  });
  return { status: r.status, data: await r.json().catch(() => ({})) };
}
function providerPanel(d) {
  const l = d.llm || {};
  const ps = l.providers || [];
  const activeId = l.active_id || "";
  const rows = ps.map((p, i) => {
    const cur = p.id === activeId;
    const meta = esc(p.protocol) + " · " + esc(p.endpoint || "") + " · " + esc(p.model) +
      (p.key_set ? " · key 已设置" : " · 无 key") + (p.enabled ? "" : " · 已停用");
    return '<div class="wrow" data-pid="' + esc(p.id) + '"><span class="wk"><b>' + esc(p.name) + '</b> ' +
      '<span style="color:var(--muted)">' + esc(p.id) + '</span>' +
      '<span style="color:var(--muted);font-size:11px">' + meta + '</span></span>' +
      '<span style="display:flex;gap:6px;align-items:center">' +
      (cur ? chip("当前", "chip--ink")
        : (p.enabled
          ? '<button class="btn" onclick="providerAct(event,\'set_active\',\'' + p.id + '\')"><span>设为主</span></button>'
          : chip("已停用", "chip--muted"))) +
      '<button class="btn" onclick="providerTest(event,\'' + p.id + '\')"><span>测试</span></button>' +
      '<button class="btn" onclick="providerEdit(\'' + p.id + '\')"><span>编辑</span></button>' +
      (i > 0 ? '<button class="btn" onclick="providerMove(\'' + p.id + '\',-1)"><span>↑</span></button>' : '') +
      (i < ps.length - 1 ? '<button class="btn" onclick="providerMove(\'' + p.id + '\',1)"><span>↓</span></button>' : '') +
      '<button class="btn" onclick="providerAct(event,\'delete\',\'' + p.id + '\')"><span>删除</span></button>' +
      "</span></div>";
  }).join("");
  return '<div class="sgrp-h">LLM Providers（' + ps.length + '）</div>' +
    (rows || '<div class="row row__v--muted">尚未配置 provider</div>') +
    '<div class="wrow"><span class="wk">新增 provider' +
    '<span style="color:var(--muted);font-size:11px">OpenAI / Anthropic；key 只写不回显</span></span>' +
    '<button class="btn btn--solid" onclick="providerEdit()"><span>新增</span></button></div>';
}
async function providerPost(body) {
  let res = await doPost("api/settings/llm/providers", body);
  if (res.status !== 200) {
    toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err");
    return null;
  }
  if (res.data.need_confirm) {
    const pv = res.data.preview || {};
    const ok = await confirmDialog(
      "确认 " + (res.data.action || "provider") + "？",
      '<div class="mfield"><span class="mfield__label">' + esc(res.data.action || "provider") + "</span>" +
        '<div class="mfield__hint">' + esc(JSON.stringify(pv)) + "</div>" +
        '<div class="mfield__hint">key 不回显</div></div>',
      "确认");
    if (!ok) return null;
    res = await doPost("api/settings/llm/providers", {
      ...body,
      confirm_token: res.data.confirm_token,
      confirm_nonce: res.data.confirm_nonce,
    });
    if (res.status !== 200) {
      toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err");
      return null;
    }
  }
  return res.data;
}
async function providerTest(ev, id) {
  const done = setBusy(ev && ev.target && ev.target.closest("button"), "测试中…");
  const res = await doPost("api/settings/llm/providers", { action: "test", id: id });
  done();
  if (res.status !== 200) { toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err"); return; }
  toast(res.data.ok ? "连接正常：" + id : res.data.detail, res.data.ok ? "ok" : "err");
}
async function providerAct(ev, action, id) {
  const ps = (lastSettings.llm || {}).providers || [];
  const p = ps.find(x => x.id === id);
  const label = p ? (p.name + " / " + p.model) : id;
  const verb = action === "set_active" ? "切换中…" : action === "delete" ? "删除中…" : "保存中…";
  const done = setBusy(ev && ev.target && ev.target.closest("button"), verb);
  const data = await providerPost({ action: action, id: id });
  done();
  if (!data || !data.ok) return;
  await load();
  if (action === "set_active") {
    toast("已切换主模型 → " + label);
    flashRow(id);
  } else if (action === "delete") {
    toast("已删除 provider：" + id);
  } else {
    toast("已更新 provider：" + id);
  }
}
async function providerMove(id, dir) {
  const ps = (lastSettings.llm || {}).providers || [];
  const ids = ps.map(p => p.id);
  const i = ids.indexOf(id), j = i + dir;
  if (i < 0 || j < 0 || j >= ids.length) return;
  const tmp = ids[i]; ids[i] = ids[j]; ids[j] = tmp;
  const data = await providerPost({ action: "reorder", ids: ids });
  if (data && data.ok) { await load(); toast("已更新 provider 顺序"); }
}
let modalOnSave = null;
let modalResolve = null;
// 被 confirmDialog 暂存的编辑框（DOM 节点摘下存内存，事件与已填值都在）。
// 确认取消/动作失败时原样恢复——「保存前弹确认，取消后表单还在」。
let _stashedModal = null;
// 打开编辑框时的输入快照 + 恢复后的强制脏标记（未保存内容回来了就是脏的）
let _modalSnapshot = "";
let _modalForceDirty = false;
function _removeModal() {
  const m = document.getElementById("modalMask");
  if (m) m.remove();
}
function _collectModalInputs() {
  const m = document.getElementById("modalMask");
  if (!m) return "";
  return JSON.stringify(
    [...m.querySelectorAll("input,select,textarea")].map(el =>
      el.type === "checkbox" || el.type === "radio" ? el.checked : el.value
    )
  );
}
function _snapshotModal() {
  _modalSnapshot = _collectModalInputs();
  _modalForceDirty = false;
}
function _modalDirty() {
  return _modalForceDirty || _collectModalInputs() !== _modalSnapshot;
}
function closeModal() {
  // 关闭当前 modal。若当前是**确认框**且有暂存的编辑框（confirmDialog 打开时
  // 摘下的），恢复它——取消确认 = 回到编辑现场，带着已填的值；若当前是
  // **编辑框**自身（用户取消/保存成功后的收尾），暂存一并丢弃。
  const isConfirm = modalResolve !== null;
  _removeModal();
  modalOnSave = null;
  const r = modalResolve;
  modalResolve = null;
  if (r) r(false);
  if (isConfirm) _restoreStashed();
  else { _stashedModal = null; _modalForceDirty = false; }
  cancelArmed = false;
}
function closeModalGuarded() {
  // 编辑框「取消」按钮：有未保存修改时第一次点只警告，2.5s 内再点才真关。
  // 误触（点蒙层已禁用、ESC 有脏检查，这里是最后一道）不该丢掉填了一半的表单。
  if (_modalDirty() && !cancelArmed) {
    cancelArmed = true;
    toast("还有未保存的修改：再点一次「取消」将丢弃", "warn");
    setTimeout(() => { cancelArmed = false; }, 2500);
    return;
  }
  closeModal();
}
let cancelArmed = false;
function _restoreStashed() {
  if (!_stashedModal) return;
  // DOM 节点从内存挂回：事件监听与用户已填的输入值原样保留
  document.body.appendChild(_stashedModal.node);
  modalOnSave = _stashedModal.onSave;
  _bindModalSave();
  _modalForceDirty = true; // 恢复回来的就是「填过还没保存」的内容
  _stashedModal = null;
}
function confirmDialog(title, body, label) {
  // 纯确认对话框（防手滑 + 展示 old/new）：2FA 已前移到登录，写操作本身的
  // 门禁是登录签发的会话凭证 + 后端 challenge 绑定值（防确认框与实际写入
  // 不一致），这里不再收验证码。
  // 若当前开着编辑框：摘下暂存而非销毁——确认取消（closeModal）或失败后
  // 编辑框都会原样回来；确认成功则先恢复、由调用方成功后 closeModal 收尾
  // （用户全程看着自己的编辑在场，不会「莫名消失」）。
  return new Promise(resolve => {
    const editing = document.getElementById("modalMask");
    if (editing && modalOnSave) {
      editing.remove();
      _stashedModal = { node: editing, onSave: modalOnSave };
      modalOnSave = null;
    } else {
      _removeModal();
    }
    modalResolve = resolve;
    document.body.insertAdjacentHTML("beforeend",
      '<div id="modalMask" class="modal-mask"><div class="modal">' +
        '<div class="modal__hd mono">' + esc(title) + "</div>" +
        '<div class="modal__bd">' + body + "</div>" +
        '<div class="modal__ft">' +
          '<button class="btn" onclick="closeModal()"><span>取消</span></button>' +
          '<button class="btn btn--solid" id="modalOk"><span>' + esc(label || "确认") + "</span></button>" +
        "</div></div></div>");
    // modal 语义：只能通过按钮操作。点蒙层不关闭——误触蒙层丢掉已填表单
    // 是实测踩过的坑（2026-10-31 管理员反馈）。
    document.getElementById("modalOk").onclick = () => {
      _removeModal();
      modalOnSave = null;
      const r = modalResolve;
      modalResolve = null;
      _restoreStashed();
      if (r) r(true);
    };
  });
}
function openModal(title, body, onSave) {
  closeModal();
  // 防御：切换编辑框时废弃任何未消费的暂存（正常路径到不了这里还带着
  // stash——mask 全屏遮挡下点不到页面按钮；留着会在恢复时出现双 modalMask）
  _stashedModal = null;
  document.body.insertAdjacentHTML("beforeend",
    '<div id="modalMask" class="modal-mask"><div class="modal">' +
      '<div class="modal__hd mono">' + esc(title) + "</div>" +
      '<div class="modal__bd">' + body + "</div>" +
      '<div class="modal__ft">' +
        '<button class="btn" onclick="closeModalGuarded()"><span>取消</span></button>' +
        '<button class="btn btn--solid" id="modalSave"><span>保存</span></button>' +
      "</div></div></div>");
  // 同上：点蒙层不关闭（modal 必须经按钮关闭）
  modalOnSave = onSave;
  _snapshotModal();
  _bindModalSave();
}
function _bindModalSave() {
  const btn = document.getElementById("modalSave");
  if (btn) btn.onclick = async () => {
    if (modalOnSave) await modalOnSave();
  };
}
function field(label, html, hint) {
  return '<div class="mfield"><span class="mfield__label">' + esc(label) + "</span>" + html +
    (hint ? '<div class="mfield__hint">' + esc(hint) + "</div>" : "") + "</div>";
}
function providerEdit(id) {
  const ps = (lastSettings.llm || {}).providers || [];
  const p = ps.find(x => x.id === id) ||
    { name: "", protocol: "openai", endpoint: "", model: "", enabled: true, key_set: false, temperature: null, max_tokens: null };
  const sel = (v, want) => (v === want ? " selected" : "");
  const body =
    field("展示名", '<input id="pvName" class="mfield__input" value="' + esc(p.name) + '">') +
    field("协议",
      '<select id="pvProtocol" class="mfield__sel">' +
        '<option value="openai"' + sel(p.protocol, "openai") + ">OpenAI 兼容（/chat/completions）</option>" +
        '<option value="anthropic"' + sel(p.protocol, "anthropic") + ">Anthropic Messages（/v1/messages）</option>" +
      "</select>") +
    field("端点", '<input id="pvEndpoint" class="mfield__input" value="' + esc(p.endpoint || "") + '" placeholder="https://api.stepfun.com/v1">') +
    field("模型名", '<input id="pvModel" class="mfield__input" value="' + esc(p.model) + '">') +
    field("API key",
      '<input id="pvKey" class="mfield__input" type="password" value="" placeholder="' +
        (p.key_set ? "已设置；留空 = 保持不变" : "只写不回显") + '">') +
    field("启用",
      '<select id="pvEnabled" class="mfield__sel">' +
        '<option value="1"' + (p.enabled ? " selected" : "") + ">启用</option>" +
        '<option value="0"' + (!p.enabled ? " selected" : "") + ">停用</option>" +
      "</select>") +
    field("温度（可选）", '<input id="pvTemp" class="mfield__input" value="' + esc(p.temperature == null ? "" : p.temperature) + '" placeholder="留空 = 使用全局默认">') +
    field("max_tokens（可选）", '<input id="pvMaxTokens" class="mfield__input" value="' + esc(p.max_tokens == null ? "" : p.max_tokens) + '" placeholder="留空 = 使用全局默认">');
  openModal(id ? "编辑 Provider · " + p.name : "新增 Provider", body, async () => {
    const name = document.getElementById("pvName").value.trim();
    const protocol = document.getElementById("pvProtocol").value;
    const endpoint = document.getElementById("pvEndpoint").value.trim();
    const model = document.getElementById("pvModel").value.trim();
    const key = document.getElementById("pvKey").value;
    const enabled = document.getElementById("pvEnabled").value === "1";
    const temp = document.getElementById("pvTemp").value.trim();
    const maxTokens = document.getElementById("pvMaxTokens").value.trim();
    if (!name || !endpoint || !model) { toast("展示名 / 端点 / 模型名不能为空", "err"); return; }
    const provider = { name: name, protocol: protocol, endpoint: endpoint, model: model, enabled: enabled };
    if (id) provider.id = id;
    if (key) provider.api_key = key;
    if (temp !== "") provider.temperature = temp;
    if (maxTokens !== "") provider.max_tokens = maxTokens;
    const data = await providerPost({ action: "save", provider: provider });
    if (data && data.ok) {
      closeModal();
      await load();
      toast("已保存 provider：" + name);
    }
  });
}
// M3 Embedding 编辑：modal 表单（挂 body 下，不受 5s 轮询清空）。端点/key 是
// 凭据，用密码框只写不回显（留空=保持不变）；保存时逐个走 writeSetting
// （单键 + 两段确认），未改动的非凭据项跳过以减少确认次数。
function embeddingEdit() {
  const emb = ((lastSettings.model_config || {}).embedding) || {};
  const body =
    field("模型名", '<input id="emModel" class="mfield__input" value="' + esc(emb.model || "") + '" placeholder="text-embedding-3-small">') +
    field("维度", '<input id="emDim" class="mfield__input" value="' + esc(emb.dim || "") + '" placeholder="2048">') +
    field("端点", '<input id="emEndpoint" class="mfield__input" type="password" value="" placeholder="' +
      (emb.endpoint_set ? "已设置；留空 = 保持不变" : "https://...（留空走本地 hash 降级）") + '">') +
    field("API Key", '<input id="emKey" class="mfield__input" type="password" value="" placeholder="' +
      (emb.key_set ? "已设置；留空 = 保持不变" : "只写不回显") + '">');
  openModal("编辑 Embedding 配置", body, async () => {
    const model = document.getElementById("emModel").value.trim();
    const dim = document.getElementById("emDim").value.trim();
    const endpoint = document.getElementById("emEndpoint").value.trim();
    const key = document.getElementById("emKey").value.trim();
    // 不提前关框：每个 writeSetting 的确认框会暂存编辑框，任一确认取消都
    // 带原值恢复；全部写成功才在此收尾（旧实现先关框，取消一处就全丢）。
    // 取消任一键即中止剩余（框已带着原值回来，改完可整单重试）
    if (model && model !== (emb.model || "")) { if (!await writeSetting("EMBEDDING_MODEL", model)) return; }
    if (dim && dim !== (emb.dim || "")) { if (!await writeSetting("EMBEDDING_DIM", dim)) return; }
    if (endpoint) { if (!await writeSetting("EMBEDDING_BASE_URL", endpoint)) return; }
    if (key) { if (!await writeSetting("EMBEDDING_API_KEY", key)) return; }
    closeModal();
  });
}
// M4 搜索源 CRUD：多源按顺序 fallback。照搬 provider* 但无 set_active（顺序即
// 优先级），格式下拉动态渲染（数据源 = 后端 model_config.search.formats，
// 即 search_providers.FORMATS 注册表——加格式只改后端）。key 密码框只写不回显。
function searchProviderPanel(d) {
  const s = ((d.model_config || {}).search) || {};
  const ps = s.providers || [];
  const fmtNames = (s.formats || []).map(f => f.value).join(" / ");
  const degraded = s.degraded
    ? '<div class="row" style="color:var(--warn)">search-providers.json 损坏：运行态已回落 ' +
      'env 单源（SEARCH_API_KEY）。请修复或删除该文件后重载。</div>'
    : "";
  const rows = ps.map((p, i) => {
    const meta = esc(p.format) + " · " + (p.endpoint ? esc(p.endpoint) : "默认端点") +
      (p.key_set ? " · key 已设置" : " · 无 key") + (p.enabled ? "" : " · 已停用");
    return '<div class="wrow" data-pid="' + esc(p.id) + '"><span class="wk"><b>' + esc(p.name) + '</b> ' +
      '<span style="color:var(--muted)">' + esc(p.id) + '</span>' +
      '<span style="color:var(--muted);font-size:11px">' + meta + '</span></span>' +
      '<span style="display:flex;gap:6px;align-items:center">' +
      (p.enabled ? "" : chip("已停用", "chip--muted")) +
      '<button class="btn" onclick="searchProviderTest(event,\'' + p.id + '\')"><span>测试</span></button>' +
      '<button class="btn" onclick="searchProviderEdit(\'' + p.id + '\')"><span>编辑</span></button>' +
      (i > 0 ? '<button class="btn" onclick="searchProviderMove(\'' + p.id + '\',-1)"><span>↑</span></button>' : '') +
      (i < ps.length - 1 ? '<button class="btn" onclick="searchProviderMove(\'' + p.id + '\',1)"><span>↓</span></button>' : '') +
      '<button class="btn" onclick="searchProviderAct(event,\'delete\',\'' + p.id + '\')"><span>删除</span></button>' +
      "</span></div>";
  }).join("");
  return '<div class="sgrp-h">搜索源（' + ps.length + '，按顺序 fallback）</div>' +
    degraded +
    (rows || '<div class="row row__v--muted">尚未配置搜索源</div>') +
    '<div class="wrow"><span class="wk">新增搜索源' +
    '<span style="color:var(--muted);font-size:11px">' + esc(fmtNames) + '；key 只写不回显</span></span>' +
    '<button class="btn btn--solid" onclick="searchProviderEdit()"><span>新增</span></button></div>';
}
async function searchProviderPost(body) {
  let res = await doPost("api/settings/search/providers", body);
  if (res.status !== 200) {
    toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err");
    return null;
  }
  if (res.data.need_confirm) {
    const pv = res.data.preview || {};
    const ok = await confirmDialog(
      "确认 " + (res.data.action || "搜索源") + "？",
      '<div class="mfield"><span class="mfield__label">' + esc(res.data.action || "搜索源") + "</span>" +
        '<div class="mfield__hint">' + esc(JSON.stringify(pv)) + "</div>" +
        '<div class="mfield__hint">key 不回显</div></div>',
      "确认");
    if (!ok) return null;
    res = await doPost("api/settings/search/providers", {
      ...body,
      confirm_token: res.data.confirm_token,
      confirm_nonce: res.data.confirm_nonce,
    });
    if (res.status !== 200) {
      toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err");
      return null;
    }
  }
  return res.data;
}
async function searchProviderTest(ev, id) {
  const done = setBusy(ev && ev.target && ev.target.closest("button"), "测试中…");
  const res = await doPost("api/settings/search/providers", { action: "test", id: id });
  done();
  if (res.status !== 200) { toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err"); return; }
  toast(res.data.ok ? "连接正常：" + id : res.data.detail, res.data.ok ? "ok" : "err");
}
async function searchProviderAct(ev, action, id) {
  const ps = ((lastSettings.model_config || {}).search || {}).providers || [];
  const p = ps.find(x => x.id === id);
  const label = p ? (p.name + " / " + p.format) : id;
  const done = setBusy(ev && ev.target && ev.target.closest("button"), action === "delete" ? "删除中…" : "保存中…");
  const data = await searchProviderPost({ action: action, id: id });
  done();
  if (data && data.ok) {
    await load();
    flashRow(id);
    toast(action === "delete" ? "已删除搜索源：" + label : "已更新搜索源：" + label);
  }
}
async function searchProviderMove(id, dir) {
  const ps = ((lastSettings.model_config || {}).search || {}).providers || [];
  const idx = ps.findIndex(x => x.id === id);
  const j = idx + dir;
  if (idx < 0 || j < 0 || j >= ps.length) return;
  const ids = ps.map(x => x.id);
  [ids[idx], ids[j]] = [ids[j], ids[idx]];
  const data = await searchProviderPost({ action: "reorder", ids: ids });
  if (data && data.ok) { await load(); toast("已更新搜索源顺序"); }
}
function searchProviderEdit(id) {
  const s = ((lastSettings.model_config || {}).search) || {};
  const ps = s.providers || [];
  const p = ps.find(x => x.id === id) ||
    { name: "", format: "bocha", endpoint: "", key_set: false, enabled: true };
  const sel = (v, want) => (v === want ? " selected" : "");
  // 格式下拉数据源 = model_config.search.formats（后端 FORMATS 注册表）；异常
  // 缺失时回落「仅当前值」保证编辑弹窗可用
  const formats = (s.formats && s.formats.length)
    ? s.formats
    : [{ value: p.format, label: p.format }];
  const fmtOptions = formats.map(f =>
    '<option value="' + esc(f.value) + '"' + sel(p.format, f.value) + ">" +
    esc(f.label || f.value) + "</option>").join("");
  const body =
    field("展示名", '<input id="spName" class="mfield__input" value="' + esc(p.name) + '">') +
    field("格式",
      '<select id="spFormat" class="mfield__sel">' + fmtOptions + "</select>") +
    field("端点（可选）", '<input id="spEndpoint" class="mfield__input" value="' + esc(p.endpoint || "") + '" placeholder="留空用格式默认端点">') +
    field("API key",
      '<input id="spKey" class="mfield__input" type="password" value="" placeholder="' +
        (p.key_set ? "已设置；留空 = 保持不变" : "只写不回显") + '">') +
    field("启用",
      '<select id="spEnabled" class="mfield__sel">' +
        '<option value="1"' + (p.enabled ? " selected" : "") + ">启用</option>" +
        '<option value="0"' + (!p.enabled ? " selected" : "") + ">停用</option>" +
      "</select>");
  openModal(id ? "编辑搜索源 · " + p.name : "新增搜索源", body, async () => {
    const name = document.getElementById("spName").value.trim();
    const format = document.getElementById("spFormat").value;
    const endpoint = document.getElementById("spEndpoint").value.trim();
    const key = document.getElementById("spKey").value;
    const enabled = document.getElementById("spEnabled").value === "1";
    if (!name) { toast("展示名不能为空", "err"); return; }
    const provider = { name: name, format: format, endpoint: endpoint, enabled: enabled };
    if (id) provider.id = id;
    if (key) provider.api_key = key;
    const data = await searchProviderPost({ action: "save", provider: provider });
    if (data && data.ok) {
      closeModal();
      await load();
      toast("已保存搜索源：" + name);
    }
  });
}
function clusterBody(c) {
  const gate = c.gate_key ? c.items.find(it => it.key === c.gate_key) : null;
  const rest = c.items.filter(it => !gate || it.key !== gate.key);
  const groups = new Map();
  rest.forEach(it => {
    const g = it.group || "其他";
    if (!groups.has(g)) groups.set(g, []);
    groups.get(g).push(it);
  });
  let html = (c.id === "llm"
    ? '<div class="wrow" style="border-bottom:none"><span class="wk">LLM Provider 管理' +
      '<span style="color:var(--muted);font-size:11px">已移至顶层「模型」标签（数据与接口同源）</span></span>' +
      '<button class="btn" onclick="setView(\'model\')"><span>前往模型</span></button></div>'
    : "") +
    (gate ? settingRow(gate, c) : "");
  groups.forEach((items, name) => {
    html += '<div class="sgrp-h">' + esc(name) + "</div>" +
      items.map(it => settingRow(it, c)).join("");
  });
  return html;
}
let CLUSTERS = [];
let currentCluster = "llm";
let clusterSearch = "";
function itemHay(it) {
  return (it.key + " " + (it.label || "") + " " + (it.description || "")).toLowerCase();
}
function renderClusterNav() {
  const nav = document.getElementById("clusterNav");
  if (!nav) return;
  nav.innerHTML = CLUSTERS.map(c => {
    const on = c.id === currentCluster;
    const open = on ? '<button class="cbtn is-on"' : '<button class="cbtn"';
    const off = c.gate_key && c.gate_value === false
      ? '<span class="cbtn__off">关</span>' : "";
    return open + ' onclick="selectCluster(\'' + c.id + '\')">' +
      esc(c.title) + off + "</button>";
  }).join("");
}
function renderClusterPanel() {
  const box = document.getElementById("clusterPanel");
  if (!box) return;
  if (clusterSearch) {
    const q = clusterSearch.toLowerCase();
    const hits = [];
    CLUSTERS.forEach(c => {
      const clusterHit = (c.title + " " + (c.description || "")).toLowerCase().includes(q);
      c.items.forEach(it => {
        if (clusterHit || itemHay(it).includes(q)) hits.push([it, c]);
      });
    });
    const byCluster = new Map();
    hits.forEach(([it, c]) => {
      if (!byCluster.has(c.id)) byCluster.set(c.id, { c: c, items: [] });
      byCluster.get(c.id).items.push(it);
    });
    box.innerHTML = panel("搜索结果", num(hits.length) + " 项", hits.length
      ? Array.from(byCluster.values()).map(({ c, items }) =>
          '<div class="sgrp-h">' + esc(c.title) + "（" + items.length + "）</div>" +
          items.map(it => settingRow(it, c)).join("")
        ).join("")
      : '<div class="row row__v--muted">没有匹配的设置项（可试键名或说明）。</div>');
    return;
  }
  const c = CLUSTERS.find(x => x.id === currentCluster) || CLUSTERS[0];
  if (!c) { box.innerHTML = ""; return; }
  const meta = num(c.total) + " 项 · 可写 " + num(c.writable) +
    (c.gate_key ? (c.enabled ? " · 已开启" : " · 簇已关闭") : "");
  box.innerHTML = panel(c.title, meta, clusterBody(c));
}
function selectCluster(id) {
  currentCluster = id;
  clusterSearch = "";
  const inp = document.getElementById("settingSearch");
  if (inp) inp.value = "";
  renderClusterNav();
  renderClusterPanel();
}
function initClusters(d) {
  CLUSTERS = d.clusters || [];
  if (!CLUSTERS.find(c => c.id === currentCluster)) {
    currentCluster = (CLUSTERS[0] || {}).id || "";
  }
  const inp = document.getElementById("settingSearch");
  if (inp && inp.value !== clusterSearch) inp.value = clusterSearch;
  renderClusterNav();
  renderClusterPanel();
}
function filterSettings(q) {
  clusterSearch = (q || "").trim();
  renderClusterPanel();
}
function settingEditor(it) {
  const raw = (it.value === null || it.value === undefined) ? "" : String(it.value);
  // 未设置时预选默认值：否则下拉会落到第一项（例如温度默认 0.7 会显示成 0）
  const cur = raw !== "" ? raw : String(it.default == null ? "" : it.default);
  if (it.kind === "bool") {
    const on = !["0", "false", "no", "off", ""].includes(cur.trim().toLowerCase());
    return '<select id="modalValue" class="mfield__sel">' +
      '<option value="true"' + (on ? " selected" : "") + ">开</option>" +
      '<option value="false"' + (!on ? " selected" : "") + ">关</option>" +
      "</select>";
  }
  if (it.options && it.options.length) {
    const opts = it.options.slice();
    if (cur && !opts.includes(cur)) opts.push(cur);
    return '<select id="modalValue" class="mfield__sel" onchange="toggleCustom(this)">' +
      opts.map(o => '<option value="' + esc(o) + '"' + (o === cur ? " selected" : "") + ">" + esc(o) + "</option>").join("") +
      '<option value="__custom">自定义…</option></select>' +
      '<input id="modalCustom" class="mfield__input" style="margin-top:6px;display:none" value="' + esc(cur) + '">';
  }
  return '<input id="modalValue" class="mfield__input" value="' + esc(cur) + '">';
}
function toggleCustom(sel) {
  const inp = document.getElementById("modalCustom");
  if (!inp) return;
  inp.style.display = sel.value === "__custom" ? "" : "none";
  if (sel.value === "__custom") inp.focus();
}
function readSettingValue() {
  const el = document.getElementById("modalValue");
  let v = el ? el.value : "";
  if (v === "__custom") {
    const c = document.getElementById("modalCustom");
    v = c ? c.value : "";
  }
  return v;
}
async function writeSetting(key, value, rev) {
  // P5 乐观锁：rev 是打开设置页时看到的版本号，写入时带回；
  // 被别人改过就 409，避免后写静默覆盖前写。
  const lock = rev ? { base_rev: rev } : {};
  let res = await doPost("api/settings/write", { key: key, value: value, ...lock });
  if (res.status !== 200) {
    toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err");
    return false;
  }
  if (res.data.need_confirm) {
    const tail = res.data.effective === "live" ? "保存后立即生效。" : "保存后需重启才生效。";
    const ok = await confirmDialog("确认写入",
      '<div class="mfield"><span class="mfield__label">' + esc(key) + "</span>" +
        '<div class="mfield__hint">' + esc(String(res.data.old ?? "（未设置）")) +
        " → " + esc(String(res.data.new)) + "</div>" +
        '<div class="mfield__hint">' + esc(tail) + "</div></div>",
      "确认写入");
    if (!ok) return false;
    res = await doPost("api/settings/write", {
      key: key, value: value, base_rev: rev || "",
      confirm_token: res.data.confirm_token,
      confirm_nonce: res.data.confirm_nonce,
    });
  }
  if (res.status === 409 && res.data.detail === "stale_revision") {
    toast("这个设置项已被别人改过，已刷新为最新值，请重新编辑", "err");
    load();
    return false;
  }
  if (res.status === 200 && res.data.ok) {
    toast((res.data.effective === "live" ? "已生效：" : "已保存（重启后生效）：") + key);
    load();
    return true;
  }
  toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err");
  return false;
}
function editKey(key) {
  const it = SETTINGS_INDEX.get(key);
  if (!it) { toast("未知设置项：" + key, "err"); return; }
  const body =
    field(it.label || it.key,
      '<div class="mfield__hint"><span class="mono">' + esc(it.key) + "</span> · " +
        (it.live ? "即时生效" : "重启生效") + " · 默认 " + esc(it.default || "—") + "</div>" +
      (it.description ? '<div class="mfield__hint">' + esc(it.description) + "</div>" : ""),
      "") +
    field("值", settingEditor(it));
  openModal("修改 · " + (it.label || it.key), body, async () => {
    const v = readSettingValue();
    if (v === "") { toast("值不能为空", "err"); return; }
    // 不先关编辑表单：writeSetting 里的 confirmDialog 会把它暂存，取消确认
    // 自动带原值恢复（旧实现这里关掉，确认一取消填的值就全没了）
    await writeSetting(key, v, it.rev);
  });
}
async function rebootBot() {
  // 原生 confirm 换页内 confirmDialog（弹窗口径统一：2026-10-31 起所有
  // 确认走同一 modal，不用浏览器原生框——样式/行为与页面其余部分割裂）
  const ok = await confirmDialog("确认重启 bot？",
    '<div class="mfield"><div class="mfield__hint">会先保存状态（防抖 flush + 归档），重启期间无法应答。</div></div>',
    "继续");
  if (!ok) return;
  let res = await doPost("api/reboot", { reason: "web-ui" });
  if (res.status !== 200) {
    toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err");
    return;
  }
  if (res.data.need_confirm) {
    const ok = await confirmDialog("确认：立即重启",
      '<div class="mfield"><div class="mfield__hint">方式：' + esc(res.data.strategy) + "</div>" +
        '<div class="mfield__hint">恢复时间取决于看门狗（通常几秒）。</div></div>',
      "立即重启");
    if (!ok) return;
    res = await doPost("api/reboot", {
      confirm_token: res.data.confirm_token,
      confirm_nonce: res.data.confirm_nonce,
      reason: "web-ui",
    });
  }
  if (res.status === 200 && res.data.ok) {
    toast("重启指令已接受（" + res.data.strategy + "），页面将在数秒内断开……");
  } else {
    toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err");
  }
}
// 「模型」标签：LLM provider 管理面板。数据与接口和设置页完全同源
// （GET /api/settings 的 llm 块 + POST /api/settings/llm/providers）——
// 2026-10-20 起设置 llm 簇只留跳转指引，管理入口收敛到这一处，避免双入口漂移。
function renderModelView(d) {
  lastSettings = d;
  const el = document.getElementById("modelView");
  if (!el) return;
  const l = d.llm || {};
  const gate = d.write_enabled ? "" :
    '<div class="row row__v--muted">受控写入未启用：可查看配置，修改需配置 ' +
    'AGENT_WEB_ALLOW_CIDRS 且 AGENT_WEB_WRITE=1（改后重启生效）。</div>';
  const mc = d.model_config || {};
  const emb = mc.embedding || {};
  const srch = mc.search || {};
  const setChip = (on) => on ? chip("已设置", "chip--ink") : chip("未设置", "row__v--muted");
  el.innerHTML =
    '<section class="sec">' + secHead("M1", "对话模型", "MODELS") +
      '<div class="sec__grid">' +
        panel("当前线路", l.line === "fallback" ? "DEGRADED" : "PRIMARY",
          row("当前生效", mono(l.active)) +
          row("线路", l.line === "fallback"
            ? chip("备用 · 主模型不可用", "chip--alert")
            : chip("主线路", "chip--ink")) +
          row("主模型", mono(l.primary)) +
          row("备用模型", l.fallback ? mono(l.fallback) : "未配置", "row__v--muted")) +
      "</div></section>" +
    '<section class="sec">' + secHead("M2", "Providers", "CRUD") +
      '<div class="sec__grid">' + panel("LLM Providers", (l.providers || []).length + " 个",
        gate + providerPanel(d)) +
      "</div></section>" +
    '<section class="sec">' + secHead("M3", "Embedding 与向量", "EMBEDDING") +
      '<div class="sec__grid">' + panel("Embedding", "语义检索",
        gate +
        row("模型", mono(emb.model || "—（本地 hash 降级）")) +
        row("维度", num(emb.dim || "—")) +
        row("端点", setChip(emb.endpoint_set)) +
        row("API Key", setChip(emb.key_set)) +
        '<div class="wrow"><span class="wk">修改 embedding 配置' +
          '<span style="color:var(--muted);font-size:11px">改后重启生效</span></span>' +
          '<button class="btn" onclick="embeddingEdit()"><span>编辑</span></button></div>') +
      "</div></section>" +
    '<section class="sec">' + secHead("M4", "联网搜索", "SEARCH") +
      '<div class="sec__grid">' + panel("搜索源（按顺序 fallback）", (srch.providers || []).length + " 个",
        gate +
        row("语言", mono(srch.lang || "zh-CN")) +
        row("返回条数", num(srch.max_results || "—")) +
        searchProviderPanel(d)) +
      "</div></section>";
}
// 「人格」标签：导入 / 编辑 / 删除 persona（写面门禁 + 两段确认，同 provider）。
// 表单化导入：.md 文件只做前端预填（解析 frontmatter），最终保存走后端
// render_persona_md 校验——前端解析填错最多填错表单，落盘内容以后端为准。
//
// **表单只建一次、列表局部刷新**：5s 轮询的 load() 会重进本函数，整体重写
// innerHTML 会把用户正在填的表单清空（2026-10-20 实测反馈：填到一半每几秒
// 被清）。provider 面板没这问题因为它的表单在 modal 里（挂在 body 下）。
function renderPersonaView(d) {
  const el = document.getElementById("personaView");
  if (!el) return;
  if (!el.dataset.built) {
    el.innerHTML =
      '<section class="sec">' + secHead("P1", "导入 / 编辑人格", "IMPORT") +
        '<div class="sec__grid">' + panel("新建人格", "frontmatter 自动生成 · 同名覆盖自动备份",
          '<div class="mfield"><span class="mfield__label">名字（字母/数字/_-，即文件名）</span>' +
            '<input id="psName" class="mfield__input" placeholder="如 fortune_teller" spellcheck="false"></div>' +
          '<div class="mfield"><span class="mfield__label">描述（/persona list 展示，≤500 字）</span>' +
            '<input id="psDesc" class="mfield__input" placeholder="玄学顾问人格"></div>' +
          '<div class="mfield"><span class="mfield__label">正文（注入 system prompt 的行为指南，≤20000 字）</span>' +
            '<textarea id="psBody" class="mfield__input" rows="10" placeholder="现在你是一位……"></textarea></div>' +
          '<div class="mfield"><span class="mfield__label">默认人格</span>' +
            '<select id="psDefault" class="mfield__sel"><option value="0">否</option><option value="1">是</option></select>' +
            '<div class="mfield__hint">多个 default 时按名称排序取第一个；本操作不改其它文件</div></div>' +
          '<div class="mfield"><span class="mfield__label">从 .md 文件填入（解析 frontmatter 预填表单）</span>' +
            '<input id="psFile" type="file" accept=".md,.markdown,.txt,text/markdown,text/plain" class="inp" onchange="personaFillFromFile(this)"></div>' +
          '<div class="wrow" style="border-bottom:none"><span class="wk">保存' +
            '<span style="color:var(--muted);font-size:11px">同名覆盖（自动备份旧文件）· 两段确认</span></span>' +
            '<button class="btn btn--solid" onclick="personaSave()"><span>保存</span></button></div>') +
        "</div></section>" +
      '<section class="sec">' + secHead("P2", "已有的人格", "LIST") +
        '<div class="sec__grid"><div id="personaLists"></div></div></section>' +
      '<section class="sec">' + secHead("P3", "群人格", "GROUP") +
        '<div class="sec__grid">' + panel("设置群人格", "群内所有人共享 · 优先级最高 · 立即生效",
          '<div class="mfield"><span class="mfield__label">群号（ASCII 数字）</span>' +
            '<input id="pgGroup" class="mfield__input" list="psGroupList" placeholder="如 123456789" spellcheck="false">' +
            '<datalist id="psGroupList"></datalist>' +
            '<div class="mfield__hint">下拉建议来自已知会话群与群统计白名单</div></div>' +
          '<div class="mfield"><span class="mfield__label">人格</span>' +
            '<select id="pgPersona" class="mfield__sel"></select></div>' +
          '<div class="wrow" style="border-bottom:none"><span class="wk">保存' +
            '<span style="color:var(--muted);font-size:11px">覆盖已有配置 · 两段确认</span></span>' +
            '<button class="btn btn--solid" onclick="personaGroupSave()"><span>保存</span></button></div>') +
        "</div></section>" +
      '<section class="sec">' + secHead("P4", "已配置的群人格", "LIST") +
        '<div class="sec__grid"><div id="personaGroups"></div></div></section>';
    el.dataset.built = "1";
  }
  renderPersonaList(d);
  renderPersonaGroups(d);
}

// 群人格区块的局部刷新：下拉建议 / 人格选项 / 已配置列表。轮询只更新这些，
// 不碰用户正在填的表单（同 P1 的原因）。
function renderPersonaGroups(d) {
  const groups = d.group_personas || [];
  const dl = document.getElementById("psGroupList");
  if (dl) {
    dl.innerHTML = (d.known_groups || [])
      .map(g => '<option value="' + esc(g) + '"></option>').join("");
  }
  const sel = document.getElementById("pgPersona");
  if (sel) {
    const ps = d.personas || [];
    const cur = sel.value;
    const sig = ps.map(p => p.name).join(",");
    // 只有人格列表变化才重建 options，避免轮询打断正在展开的下拉
    if (sel.dataset.sig !== sig) {
      sel.innerHTML = ps.map(p => '<option value="' + esc(p.name) + '">' +
        esc(p.name) + "</option>").join("");
      sel.dataset.sig = sig;
    }
    if (cur && ps.some(p => p.name === cur)) sel.value = cur;
  }
  const box = document.getElementById("personaGroups");
  if (!box) return;
  const gate = d.write_enabled ? "" :
    '<div class="row row__v--muted">受控写入未启用：群人格配置需配置 ' +
    'AGENT_WEB_ALLOW_CIDRS 且 AGENT_WEB_WRITE=1（改后重启生效）。</div>';
  const rows = groups.map(g =>
    '<div class="wrow" data-gid="' + esc(g.group_id) + '"><span class="wk"><b>' +
      esc(g.group_id) + "</b> " +
      '<span style="color:var(--muted);font-size:11px">→ ' + esc(g.persona) + "</span></span>" +
      '<span><button class="btn" onclick="personaGroupDelete(\'' + esc(g.group_id) +
      '\')"><span>清除</span></button></span></div>').join("");
  box.innerHTML = panel("群人格配置", groups.length + " 个",
    gate + (rows || '<div class="row row__v--muted">尚未配置群人格</div>'));
}
function renderPersonaList(d) {
  const box = document.getElementById("personaLists");
  if (!box) return;
  const ps = d.personas || [];
  const gate = d.write_enabled ? "" :
    '<div class="row row__v--muted">受控写入未启用：可查看人格列表，导入/编辑/删除需配置 ' +
    'AGENT_WEB_ALLOW_CIDRS 且 AGENT_WEB_WRITE=1（改后重启生效）。</div>';
  const rows = ps.map(p =>
    '<div class="wrow" data-pname="' + esc(p.name) + '"><span class="wk"><b>' + esc(p.name) + "</b> " +
      (p.default ? chip("默认", "chip--ink") : "") +
      '<span style="color:var(--muted);font-size:11px">' + esc(p.description || "（无描述）") +
      (p.mtime ? " · " + new Date(p.mtime * 1000).toLocaleString() : "") + "</span></span>" +
      '<span style="display:flex;gap:6px;align-items:center">' +
      '<button class="btn" onclick="personaEdit(\'' + esc(p.name) + '\')"><span>编辑</span></button>' +
      (p.default ? "" : '<button class="btn" onclick="personaDelete(\'' + esc(p.name) + '\')"><span>删除</span></button>') +
      "</span></div>").join("");
  box.innerHTML = panel("Personas", ps.length + " 个",
    gate + (rows || '<div class="row row__v--muted">目录下没有可用的人格文件</div>'));
}
async function personaFillFromFile(input) {
  const f = input.files && input.files[0];
  if (!f) return;
  const text = await f.text();
  let name = "", desc = "", body = text;
  if (text.startsWith("---")) {
    const end = text.indexOf("\n---", 3);
    if (end > 0) {
      const head = text.slice(4, end);
      body = text.slice(end + 4);
      head.split("\n").forEach(line => {
        const m = line.match(/^(name|description):\s*(.*)$/);
        if (m) {
          if (m[1] === "name") name = m[2].trim();
          else desc = m[2].trim();
        }
      });
    }
  }
  document.getElementById("psName").value = name || f.name.replace(/\.(md|markdown|txt)$/i, "");
  document.getElementById("psDesc").value = desc;
  document.getElementById("psBody").value = body.trim();
  toast("已从文件填入：" + f.name, "ok");
}
async function personaSave() {
  const name = document.getElementById("psName").value.trim();
  const description = document.getElementById("psDesc").value.trim();
  const body = document.getElementById("psBody").value;
  const isDefault = document.getElementById("psDefault").value === "1";
  if (!name) { toast("名字不能为空", "err"); return; }
  const payload = { name: name, description: description, body: body, default: isDefault };
  let res = await doPost("api/personas/save", payload);
  if (res.status !== 200) { toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err"); return; }
  if (res.data.need_confirm) {
    const pv = res.data.preview || {};
    const ok = await confirmDialog(
      pv.overwrite ? "覆盖已有同名人格？（旧文件自动备份）" : "确认导入人格？",
      '<div class="mfield"><span class="mfield__label">' + esc(pv.name || name) + "</span>" +
        '<div class="mfield__hint">' + esc("描述：" + (pv.description || "（空）") + " · 正文 " +
          (pv.body_len || 0) + " 字" + (pv.default ? " · 设为默认" : "") +
          (pv.overwrite ? " · 覆盖并备份" : "")) + "</div></div>",
      "确认");
    if (!ok) return;
    res = await doPost("api/personas/save", {
      ...payload,
      confirm_token: res.data.confirm_token,
      confirm_nonce: res.data.confirm_nonce,
    });
    if (res.status !== 200) { toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err"); return; }
  }
  await load();
  toast("已保存人格：" + name + (res.data.backup ? "（旧文件已备份）" : ""));
}
async function personaEdit(name) {
  const r = await fetch("api/personas/detail/" + encodeURIComponent(name), {
    headers: { "Authorization": "Bearer " + tok() },
  });
  if (r.status !== 200) { toast("读取失败：" + name, "err"); return; }
  const p = await r.json();
  document.getElementById("psName").value = p.name;
  document.getElementById("psDesc").value = p.description || "";
  document.getElementById("psBody").value = p.body || "";
  document.getElementById("psDefault").value = p.default ? "1" : "0";
  toast("已载入 " + name + "，改完点保存（同名覆盖）");
}
async function personaDelete(name) {
  let res = await doPost("api/personas/delete", { name: name });
  if (res.status !== 200) { toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err"); return; }
  if (res.data.need_confirm) {
    const ok = await confirmDialog("删除人格 " + name + "？",
      '<div class="mfield"><span class="mfield__label">' + esc(name) + "</span>" +
      '<div class="mfield__hint">文件将从人格目录移除，用户切换记录不受影响</div></div>', "删除");
    if (!ok) return;
    res = await doPost("api/personas/delete", {
      name: name,
      confirm_token: res.data.confirm_token,
      confirm_nonce: res.data.confirm_nonce,
    });
    if (res.status !== 200) { toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err"); return; }
  }
  await load();
  toast("已删除人格：" + name);
}
async function personaGroupSave() {
  const groupId = document.getElementById("pgGroup").value.trim();
  const persona = document.getElementById("pgPersona").value;
  if (!groupId || !persona) { toast("群号和人格都不能为空", "err"); return; }
  const payload = { action: "save", group_id: groupId, persona: persona };
  let res = await doPost("api/personas/group", payload);
  if (res.status !== 200) { toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err"); return; }
  if (res.data.need_confirm) {
    const pv = res.data.preview || {};
    const ok = await confirmDialog("设置群人格？",
      '<div class="mfield"><span class="mfield__label">群 ' + esc(pv.group_id || groupId) + "</span>" +
      '<div class="mfield__hint">' + esc("本群所有人使用 " + (pv.persona || persona) +
        " · 覆盖已有配置 · 立即生效") + "</div></div>", "确认");
    if (!ok) return;
    res = await doPost("api/personas/group", {
      ...payload,
      confirm_token: res.data.confirm_token,
      confirm_nonce: res.data.confirm_nonce,
    });
    if (res.status !== 200) { toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err"); return; }
  }
  await load();
  toast("已设置群人格：群 " + groupId + " → " + persona);
}
async function personaGroupDelete(groupId) {
  const payload = { action: "delete", group_id: groupId };
  let res = await doPost("api/personas/group", payload);
  if (res.status !== 200) { toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err"); return; }
  if (res.data.need_confirm) {
    const ok = await confirmDialog("清除群 " + groupId + " 的人格？",
      '<div class="mfield"><span class="mfield__label">群 ' + esc(groupId) + "</span>" +
      '<div class="mfield__hint">清除后本群回落到用户选择 / 全局默认人格</div></div>', "清除");
    if (!ok) return;
    res = await doPost("api/personas/group", {
      ...payload,
      confirm_token: res.data.confirm_token,
      confirm_nonce: res.data.confirm_nonce,
    });
    if (res.status !== 200) { toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err"); return; }
  }
  await load();
  toast("已清除群人格：" + groupId);
}
function renderSettings(d) {
  lastSettings = d;
  const live = [], boot = [];

  const l = d.llm || {};
  live.push(panel("LLM 线路", null,
    row("主模型", mono(l.primary)) +
    row("备用模型", l.fallback ? mono(l.fallback) : "未配置", "row__v--muted") +
    row("当前生效", mono(l.active)) +
    row("线路", l.line === "fallback" ? chip("备用线路", "chip--alert") : chip("主线路", "chip--ink"))));
  const f = d.runtime_flags || {};
  const ww = f.wake_words || [];
  live.push(panel("运行开关", null,
    boolRow("vision", f.vision) +
    boolRow("群聊上下文", f.group_context) +
    row("唤醒词", ww.length ? ww.map(w => '<span class="mono">' + esc(w) + "</span>").join(" &middot; ") : "未配置", "row--stack")));
  const b = d.budget || {};
  const today = b.today || {};
  live.push(panel("预算限额", null,
    row("今日上限", b.daily_tokens ? num(b.daily_tokens) + " tok" : "未设上限") +
    row("闸门", b.enforce ? chip("硬闸 · 超限拦截", "chip--hatch") : "软闸 · 仅告警") +
    row("今日已用", num(today.total) + " tok", "row__v--muted") +
    row("今日成本", (b.cost_today === null || b.cost_today === undefined) ? "未配单价" : "≈ " + Number(b.cost_today).toFixed(2) + " 元", "row__v--muted")));

  const m = d.memory_summary || {};
  boot.push(panel("记忆与摘要", null,
    boolRow("事实抽取", m.extract_facts) +
    boolRow("历史裁剪与滚动摘要", m.summary_enabled) +
    row("召回条数 / 阈值", num(m.memory_facts_top_k) + " / " + (m.memory_facts_threshold === null || m.memory_facts_threshold === undefined ? "—" : m.memory_facts_threshold)) +
    row("历史 token 预算", num(m.history_token_budget)) +
    row("摘要参数", "out " + num(m.summary_max_tokens) + " · fetch " + num(m.summary_fetch_limit) + " · chars " + num(m.summary_max_chars), "row__v--muted") +
    row("历史闲置阈值", num(m.history_stale_after) === 0 ? "关闭" : num(m.history_stale_after) + " 秒", "row__v--muted") +
    row("历史时间边界", num(m.history_max_age_hours) === 0 ? "关闭" : num(m.history_max_age_hours) + " 小时", "row__v--muted")));
  // 思考步数支持热更新（REVIEW M-3）：值直接读 engine 属性，归入即时生效区
  live.push(panel("工具循环", null,
    row("思考步数（工具循环上限）", num(m.max_iterations) +
      (m.max_iterations_effective === "live" ? " · 即时生效" : " · 重启生效"), "row__v--muted")));
  const r = d.rag || null;
  boot.push(panel("RAG 检索", null, r ?
    boolRow("启用", r.enabled) +
    row("top_k / 阈值", num(r.top_k) + " / " + (r.threshold === null || r.threshold === undefined ? "—" : r.threshold)) +
    row("蒸馏 cron", mono(r.digest_cron)) +
    row("向量", r.embedding === "on" ? chip("开启", "chip--ink") : "关闭")
    : '<div class="row row__v--muted">知识库未初始化</div>'));
  const ba = d.backup_archive || {};
  const ar = ba.archive || {}, bk = ba.backup || {};
  boot.push(panel("备份与归档", null,
    row("归档目录", mono(ar.dir)) +
    row("归档保留", ar.keep_days ? num(ar.keep_days) + " 天" : "—", "row__v--muted") +
    row("备份目录", mono(bk.dir)) +
    row("备份保留", bk.keep ? num(bk.keep) + " 份" : "—", "row__v--muted") +
    row("备份 cron", mono(bk.cron)) +
    row("异地镜像", bk.mirror_dir ? mono(bk.mirror_dir) : "未配置", "row__v--muted")));

  let html =
    '<section class="sec">' + secHead("S1", "即时生效", "LIVE") +
      '<div class="sec__grid">' + live.join("") + "</div></section>" +
    '<section class="sec">' + secHead("S2", "重启生效", "BOOT") +
      '<div class="sec__grid">' + boot.join("") + "</div></section>";

  /* 受控写入（D2-1）：簇导航 + 单簇 panel。一次只看一个簇，避免长列表下滑；
     搜索时切换成跨簇结果视图。 */
  if (d.write_enabled) {
    indexSettings(d);
    const sc = (d.settings || {}).secret_count || 0;
    const tw = (d.settings || {}).total || 0;
    html += '<section class="sec">' + secHead("S3", "全部设置", "WRITE") +
      '<div class="ctools">' +
        '<input id="settingSearch" class="inp" style="flex:1;min-width:220px" ' +
          'placeholder="搜索键名 / 说明…（跨簇）" oninput="filterSettings(this.value)">' +
        '<span class="row__v--muted" style="font-size:11px">' + num(tw) +
          ' 个环境变量 · ' + num(sc) + ' 个凭据/URL 类走 SSH</span>' +
      "</div>" +
      '<div class="cnav" id="clusterNav"></div>' +
      '<div id="clusterPanel"></div>' +
      '<div class="sec__grid" style="margin-top:14px">' +
        panel("写入与重启", "标“重启生效”的项改完必须重启",
          '<div class="wrow" style="border-bottom:none"><span class="wk">重启 bot' +
          '<span style="color:var(--muted);font-size:11px">先保存状态（防抖 flush + 归档）再重启</span>' +
          '</span><button class="btn btn--solid" onclick="rebootBot()"><span>重启</span></button></div>') +
      "</div></section>";
  } else {
    html += '<section class="sec">' + secHead("S3", "全部设置", "WRITE") +
      '<div class="sec__grid">' + panel("受控写入", "未启用",
        '<div class="row row__v--muted">需配置 AGENT_WEB_ALLOW_CIDRS 且 AGENT_WEB_WRITE=1（改后重启生效）。凭据与安全边界键（API_KEY/TOKEN/SUPERUSERS 等）一律走 SSH，不做 web 写入。</div>') +
      "</div></section>";
  }

  if (d.errors && d.errors.length) {
    html += '<section class="sec">' + secHead("!!", "取数失败的部分", "ERRORS") +
      '<div class="sec__grid">' + panel("失败项", d.errors.length + " 项",
        '<div class="errs">' + d.errors.map(esc).join("\n") + "</div>") + "</div></section>";
  }
  document.getElementById("settingsView").innerHTML = html;
  initClusters(d);
}

/* ---- 日志查看：原始日志不脱敏（管理员决策 D4），同 token 门禁 ---- */
const logState = { after: 0 };
function logParams() {
  const p = new URLSearchParams({ file: document.getElementById("logFile").value || "agent.log" });
  if (logState.after > 0) p.set("after", logState.after);
  const lv = document.getElementById("logLevel").value;
  const md = document.getElementById("logModule").value.trim();
  const gr = document.getElementById("logGrep").value.trim();
  if (lv) p.set("level", lv);
  if (md) p.set("module", md);
  if (gr) p.set("grep", gr);
  return p;
}
/* ---- 记忆星云 ----------------------------------------------------------
   只画结构化分簇（类型 → 子簇），不画语义投影：短期记忆没有向量，且 1024d→3d
   只保留约 26% 的近邻结构。悬停出概览、点击取单条详情（独立接口 + 审计）。
   连线只画归属（成员 → 簇核）——没有 embedding 就没有语义连线，别加随机连点。 */
let nebState = {
  dirty: true, force: false, built: false, data: null,
  rotY: -0.22, rotX: 0.16, zoom: 1.35,
  drag: null, moved: 0, sel: null, raf: 0,
  // 多指状态：pointerId → {x,y}。单指旋转、双指捏合缩放；
  // 没有这张表时第二根手指会直接覆盖 drag，移动端双指只会乱转。
  pointers: new Map(), pinch: null
};
const NEB_ZOOM_MIN = 0.55, NEB_ZOOM_MAX = 3.4;
const NEB_KIND = [
  {c: "rgba(233,229,216,1)", r: 1.7, a: 0.95},
  {c: "rgba(150,150,172,.9)", r: 1.0, a: 0.55},
  {c: "rgba(143,180,208,1)", r: 3.0, a: 1.0},
  {c: "rgba(92,107,122,.9)", r: 0.9, a: 0.5}
];
let nebSprites = {};

function nebulaRefresh() { nebState.force = true; nebState.dirty = true; load(); }

function nebSkeleton() {
  return '<div class="nebwrap"><div class="nebhd">' +
    '<span class="mono">MEMORY NEBULA</span><span class="mono" id="nebMeta">&mdash;</span>' +
    '<button class="btn" onclick="nebulaRefresh()"><span>刷新</span></button></div>' +
    '<div class="nebbody"><div class="nebcanvas">' +
    '<canvas id="nebCv"></canvas><canvas id="nebCv2"></canvas>' +
    '<div class="nebtip" id="nebTip"></div><div class="nebcard" id="nebCard"></div></div>' +
    '<aside class="nebdetail" id="nebDetail"><div class="nebdph">点一个点看详情</div></aside></div>' +
    '<div class="neblegend mono"><span><i class="nebdot nebdot--fact"></i>长期事实</span>' +
    '<span><i class="nebdot nebdot--kb"></i>知识块（抽样）</span>' +
    '<span><i class="nebdot nebdot--session"></i>会话</span>' +
    '<span><i class="nebdot nebdot--orbit"></i>时间轨道</span></div>' +
    '<div class="nebgrid" id="nebPanel"></div></div>';
}

function nebSprite(i) {
  const k = NEB_KIND[i], rad = Math.max(3, Math.round(k.r * 2.4));
  const s = document.createElement("canvas");
  s.width = s.height = rad * 2;
  const g = s.getContext("2d");
  const gr = g.createRadialGradient(rad, rad, 0, rad, rad, rad);
  gr.addColorStop(0, k.c);
  gr.addColorStop(0.35, k.c);
  gr.addColorStop(1, "rgba(0,0,0,0)");
  g.fillStyle = gr;
  g.beginPath(); g.arc(rad, rad, rad, 0, 6.284); g.fill();
  return s;
}

/* 权重 = 簇的真实总量（该用户事实数 / 该源知识块数 / 该会话消息数）。
   取 log 是为了让 4000 条的大源压不住 5 条的小源——线性缩放会让小簇彻底消失。 */
function nebWeights(d) {
  let mx = 1;
  for (const c of (d.clusters || [])) if (c.size > mx) mx = c.size;
  nebState.maxSize = mx;
  nebState.logMax = Math.log10(1 + mx);
}
function nebW(size) {
  return Math.min(1, Math.log10(1 + Math.max(0, size)) / (nebState.logMax || 1));
}

function nebGeom(cv) {
  const r = cv.getBoundingClientRect();
  return {w: Math.max(280, Math.round(r.width || 280)), h: Math.max(240, Math.round(r.height || 240))};
}

/* 两级旋转（绕 X 倾斜 + 绕 Y 自转）+ 透视缩放。 */
function nebProject(p, w, h) {
  const rx = nebState.rotX, ry = nebState.rotY;
  const cx = Math.cos(rx), sx = Math.sin(rx);
  const y1 = p[1] * cx - p[2] * sx;
  const z1 = p[1] * sx + p[2] * cx;
  const cy = Math.cos(ry), sy = Math.sin(ry);
  const x2 = p[0] * cy - z1 * sy;
  const z2 = p[0] * sy + z1 * cy;
  const sc = nebState.zoom / (1.55 + z2 * 0.55);
  return {x: w / 2 + x2 * w * 0.46 * sc, y: h / 2 - y1 * h * 0.42 * sc, z: z2, sc: sc};
}

const NEB_LINK = [
  {c: "rgba(233,229,216,", a: 0.55},
  {c: "rgba(150,150,172,", a: 0.30},
  {c: "rgba(143,180,208,", a: 0.42},
  {c: "rgba(110,140,170,", a: 0.26}
];

function nebLinks(ctx, pts, clusters, g) {
  const buckets = {};
  for (const p of pts) (buckets[p[4]] = buckets[p[4]] || []).push(p);
  ctx.lineWidth = 1;
  for (const cid in buckets) {
    const c = clusters[cid];
    if (!c) continue;
    const arr = buckets[cid];
    // 每簇最多 6 条：全连上会把 1600 个知识块糊成实心团，子簇结构反而消失
    const step = Math.max(1, Math.ceil(arr.length / 6));
    const target = nebProject([c.x, c.y, c.z], g.w, g.h);
    const wt = nebW(c.size);
    for (let i = 0; i < arr.length; i += step) {
      const p = arr[i], spec = NEB_LINK[p[3]] || NEB_LINK[1];
      const q = nebProject(p, g.w, g.h);
      const alpha = Math.min(0.8, spec.a * (0.35 + wt));
      ctx.strokeStyle = spec.c + alpha.toFixed(3) + ")";
      ctx.beginPath();
      ctx.moveTo(q.x, q.y);
      ctx.lineTo(target.x, target.y);
      ctx.stroke();
    }
  }
}

function nebDraw() {
  const cv = document.getElementById("nebCv");
  if (!cv) return;
  const d = nebState.data || {};
  const pts = d.points || [];
  const clusters = d.clusters || [];
  const g = nebGeom(cv);
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  // 只在尺寸变化时重设宽度：拖动时每帧给 canvas.width 赋值会重新分配位图，
  // 900×600@2x 每帧 8MB，掉帧就是这么来的
  const cw = Math.round(g.w * dpr), ch = Math.round(g.h * dpr);
  if (cv.width !== cw || cv.height !== ch) { cv.width = cw; cv.height = ch; }
  const ctx = cv.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, g.w, g.h);
  for (let i = 0; i < 4; i++) if (!nebSprites[i]) nebSprites[i] = nebSprite(i);

  nebLinks(ctx, pts, clusters, g);

  const proj = pts.map((p) => nebProject(p, g.w, g.h));
  const order = proj.map((_q, i) => i).sort((a, b) => proj[a].z - proj[b].z);
  for (const i of order) {
    const p = pts[i], k = NEB_KIND[p[3]] || NEB_KIND[1];
    const cluster = clusters[p[4]];
    const wt = cluster ? nebW(cluster.size) : 0;
    const q = proj[i];
    const alpha = k.a * (0.40 + 0.60 * (1 - (q.z + 1) / 2)) * (0.45 + 0.55 * wt);
    const rad = k.r * q.sc * (0.75 + 1.15 * wt);
    ctx.globalAlpha = Math.max(0.07, alpha);
    ctx.drawImage(nebSprites[p[3]] || nebSprites[1],
      q.x - rad * 1.8, q.y - rad * 1.8, rad * 3.6, rad * 3.6);
  }

  // 簇核放在最上层：权重越高，核越大越亮（"这个源/这个人的记忆有多少"）
  for (const c of clusters) {
    const wt = nebW(c.size);
    const q = nebProject([c.x, c.y, c.z], g.w, g.h);
    const r = (5 + 17 * wt) * q.sc * 0.9;
    ctx.globalAlpha = Math.min(0.85, 0.16 + 0.5 * wt);
    ctx.drawImage(nebSprites[c.tier] || nebSprites[1], q.x - r, q.y - r, r * 2, r * 2);
  }

  if (nebState.sel) {
    const q = nebProject(nebState.sel, g.w, g.h);
    ctx.globalAlpha = 0.9;
    ctx.strokeStyle = "#f0ece0";
    ctx.lineWidth = 1;
    ctx.beginPath(); ctx.arc(q.x, q.y, 10, 0, 6.284); ctx.stroke();
  }
  ctx.globalAlpha = 1;

  const tip = document.getElementById("nebTip");
  if (tip) {
    tip.innerHTML = "POINTS " + num(pts.length) +
      "<br>拖动旋转 · 滚轮/双指缩放<br>点击看点详情";
  }
  nebBind(cv);
}

/* 拖拽只走 rAF 节流：pointermove 一帧能来好几个，直接重绘 2500 点会掉帧。
   这不是常驻动画——没有拖动就没有任何重绘。 */
function nebRedraw() {
  if (nebState.raf) return;
  nebState.raf = requestAnimationFrame(() => { nebState.raf = 0; nebDraw(); });
}

function nebClampZoom(z) {
  return Math.max(NEB_ZOOM_MIN, Math.min(NEB_ZOOM_MAX, z));
}
/* 捏合缩放的比例：以按下时的两指距离为基准，按当前距离等比缩放。
   距离为 0（两指重合/单指）时保持原值，避免除零把 zoom 变成 NaN。 */
function nebPinchZoom(startZoom, startDist, curDist) {
  if (!(startDist > 0) || !(curDist > 0)) return startZoom;
  return nebClampZoom(startZoom * (curDist / startDist));
}
function nebDist(a, b) {
  const dx = a.x - b.x, dy = a.y - b.y;
  return Math.hypot(dx, dy);
}
/* 双指时把剩余的那根手指重新锚定为拖拽起点：否则松开一指后旋转会从旧起点跳一下 */
function nebReanchor() {
  if (nebState.pointers.size !== 1) { nebState.drag = null; return; }
  const p = [...nebState.pointers.values()][0];
  nebState.drag = {x: p.x, y: p.y, ry: nebState.rotY, rx: nebState.rotX};
}
function nebBind(cv) {
  if (cv.dataset.bound) return;
  cv.dataset.bound = "1";
  cv.addEventListener("pointerdown", (e) => {
    nebState.pointers.set(e.pointerId, {x: e.clientX, y: e.clientY});
    try { cv.setPointerCapture(e.pointerId); } catch (_) { /* 老浏览器忽略 */ }
    if (nebState.pointers.size === 1) {
      nebState.drag = {x: e.clientX, y: e.clientY, ry: nebState.rotY, rx: nebState.rotX};
      nebState.moved = 0;
      nebState.pinch = null;
    } else if (nebState.pointers.size === 2) {
      const [a, b] = [...nebState.pointers.values()];
      nebState.pinch = {dist: Math.max(1, nebDist(a, b)), zoom: nebState.zoom};
      nebState.drag = null;
      nebState.moved = 999;  // 双指手势不算点击
    }
  });
  cv.addEventListener("pointermove", (e) => {
    if (nebState.pointers.has(e.pointerId)) {
      nebState.pointers.set(e.pointerId, {x: e.clientX, y: e.clientY});
    }
    if (nebState.pinch && nebState.pointers.size >= 2) {
      const [a, b] = [...nebState.pointers.values()];
      nebState.zoom = nebPinchZoom(nebState.pinch.zoom, nebState.pinch.dist, nebDist(a, b));
      nebState.moved = 999;
      nebRedraw();
      return;
    }
    if (nebState.drag && nebState.pointers.size === 1) {
      const dx = e.clientX - nebState.drag.x, dy = e.clientY - nebState.drag.y;
      nebState.moved = Math.max(nebState.moved, Math.abs(dx) + Math.abs(dy));
      nebState.rotY = nebState.drag.ry + dx * 0.008;
      nebState.rotX = Math.max(-1.25, Math.min(1.25, nebState.drag.rx + dy * 0.006));
      nebRedraw();
      return;
    }
    if (!nebState.pointers.size) nebHover(e);  // 悬停只属于鼠标
  });
  const end = (e) => {
    const had = nebState.pointers.delete(e.pointerId);
    if (nebState.pinch) {
      if (nebState.pointers.size < 2) nebState.pinch = null;
      nebReanchor();
      if (!nebState.pointers.size) nebState.drag = null;
      return;
    }
    const dragged = nebState.moved > 6;
    nebState.drag = null;
    if (had && !dragged && nebState.pointers.size === 0) nebClick(e);
  };
  cv.addEventListener("pointerup", end);
  cv.addEventListener("pointercancel", (e) => {
    nebState.pointers.delete(e.pointerId);
    if (nebState.pointers.size < 2) nebState.pinch = null;
    nebReanchor();
  });
  cv.addEventListener("pointerleave", () => { if (!nebState.pointers.size) nebLeave(); });
  cv.addEventListener("wheel", (e) => {
    e.preventDefault();
    const k = e.deltaY > 0 ? 0.9 : 1.1;
    nebState.zoom = nebClampZoom(nebState.zoom * k);
    nebRedraw();
  }, {passive: false});
}

/* 命中测试：阈值按像素面积给，滚轮放大后点变远也不会"点不中" */
function nebPick(e, limit) {
  const cv = document.getElementById("nebCv");
  const g = nebGeom(cv);
  const r = cv.getBoundingClientRect();
  const mx = e.clientX - r.left, my = e.clientY - r.top;
  const d = nebState.data || {};
  let best = null, bd = 1e9;
  for (const p of (d.points || [])) {
    const q = nebProject(p, g.w, g.h);
    const dd = (q.x - mx) * (q.x - mx) + (q.y - my) * (q.y - my);
    if (dd < bd) { bd = dd; best = {q: q, p: p, cluster: (d.clusters || [])[p[4]] || null}; }
  }
  return bd <= (limit || 520) ? best : null;
}

function nebLeave() {
  const ov = document.getElementById("nebCv2");
  if (ov) {
    const c = ov.getContext("2d");
    c.setTransform(1, 0, 0, 1, 0, 0);
    c.clearRect(0, 0, ov.width, ov.height);
  }
  const card = document.getElementById("nebCard");
  if (card) card.innerHTML = "";
}

function nebHover(e) {
  const d = nebState.data || {};
  if (!(d.points || []).length) return;
  const cv = document.getElementById("nebCv");
  const g = nebGeom(cv);
  const hit = nebPick(e, 640);
  const ov = document.getElementById("nebCv2");
  const card = document.getElementById("nebCard");
  if (!ov || !card) return;
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  const cw = Math.round(g.w * dpr), ch = Math.round(g.h * dpr);
  if (ov.width !== cw || ov.height !== ch) { ov.width = cw; ov.height = ch; }
  const oc = ov.getContext("2d");
  oc.setTransform(dpr, 0, 0, dpr, 0, 0);
  oc.clearRect(0, 0, g.w, g.h);
  if (!hit) { card.innerHTML = ""; return; }
  const tier = hit.p[3];
  const cluster = hit.cluster;
  oc.strokeStyle = tier === 0 ? "#f0ece0" : (tier === 2 ? "#8fb4d0" : "#9a9aac");
  oc.lineWidth = 1;
  oc.beginPath(); oc.arc(hit.q.x, hit.q.y, 9, 0, 6.284); oc.stroke();
  const kind = tier === 0 ? "长期事实" : tier === 1 ? "知识块" : tier === 2 ? "会话" : "时间轨道";
  card.innerHTML = "<b>" + esc(kind) + (cluster ? " · " + esc(cluster.label) : "") + "</b><br>" +
    "<i>" + (cluster ? esc(cluster.size) + " 条 · 上屏 " + esc(cluster.shown) : "—") + "</i><br>" +
    "<i>点击看详情</i>";
}

function nebClick(e) {
  const hit = nebPick(e, 640);
  if (!hit) return;
  nebState.sel = hit.p;
  nebDraw();
  nebDetail(hit);
}

function nebCloseDetail() {
  nebState.sel = null;
  const el = document.getElementById("nebDetail");
  if (el) el.innerHTML = '<div class="nebdph">点一个点看详情</div>';
  nebDraw();
}

function nebDetailHtml(kind, d) {
  const when = d.created_at ? new Date(d.created_at * 1000).toLocaleString() : "";
  if (kind === "fact") {
    return '<div class="nebdrow"><u>内容</u><div class="nebdtxt">' + esc(d.content || "") + "</div></div>" +
      '<div class="nebdmeta">' + esc(d.user_label || "") +
      (d.source ? " · " + esc(d.source) : "") + (when ? " · " + esc(when) : "") + "</div>";
  }
  if (kind === "kb") {
    return '<div class="nebdrow"><u>知识块</u><div class="nebdtxt">' + esc(d.chunk || "") + "</div></div>" +
      '<div class="nebdmeta">源 #' + esc(d.source_id || "") +
      (when ? " · " + esc(when) : "") + "</div>";
  }
  const rows = (d.recent || []).map((m) =>
    '<div class="nebdrow"><u>' + esc(m.role || "") +
    (m.created_at ? " · " + new Date(m.created_at * 1000).toLocaleTimeString() : "") +
    '</u><div class="nebdtxt">' + esc(m.text || "") + "</div></div>").join("");
  return (d.summary
      ? '<div class="nebdrow"><u>摘要</u><div class="nebdtxt">' + esc(d.summary) + "</div></div>"
      : "") +
    '<div class="nebdmeta">' + esc(d.scope === "group" ? "群聊" : "私聊") + " · " +
    num(d.messages) + " 条消息" +
    ((d.recent || []).length ? " · 最近 " + d.recent.length + " 条" : "") + "</div>" + rows;
}

async function nebDetail(hit) {
  const el = document.getElementById("nebDetail");
  if (!el) return;
  const cluster = hit.cluster || {};
  const kind = cluster.tier === 0 ? "fact" : cluster.tier === 1 ? "kb" : "session";
  const id = hit.p[5] || 0;
  const head = '<div class="nebdhd"><b>' + esc(cluster.label || "—") + "</b>" +
    '<button class="btn" onclick="nebCloseDetail()"><span>关闭</span></button></div>';
  if (!id) {
    el.innerHTML = head + '<div class="nebdph">这个点是时间轨道，不代表单条记录。</div>';
    return;
  }
  el.innerHTML = head + '<div class="nebdph">读取中…</div>';
  try {
    const r = await fetch("api/memory/nebula/item?kind=" + kind + "&id=" + id,
      {headers: {"Authorization": "Bearer " + tok()}});
    if (r.status === 401 || r.status === 403) {
      el.innerHTML = head + '<div class="nebdph">会话已过期，请重新登录。</div>';
      return;
    }
    if (!r.ok) throw new Error(r.status === 404 ? "该记录已不存在（可能刚被删除）" : "读取失败 " + r.status);
    el.innerHTML = head + nebDetailHtml(kind, await r.json());
  } catch (err) {
    el.innerHTML = head + '<div class="nebdph">' + esc(String(err.message || err)) + "</div>";
  }
}

function nebPanel(d) {
  const db = d.db || {}, sm = d.sampling || {};
  const meta = document.getElementById("nebMeta");
  if (meta) {
    const t = d.generated_at ? new Date(d.generated_at * 1000).toLocaleTimeString() : "—";
    meta.textContent = ((d.errors || []).length ? "降级 · " + d.errors[0] : "已加载") + " · " + t;
  }
  const cell = (label, value, sub) => '<div class="nebcell"><b>' + value + "</b><i>" +
    label + (sub ? " · " + sub : "") + "</i></div>";
  const panel = document.getElementById("nebPanel");
  if (!panel) return;
  panel.innerHTML =
    cell("知识块", num(db.kb_chunks), "抽样 " + num(sm.shown)) +
    cell("长期事实", num(db.facts), "全部上屏") +
    cell("消息 / 会话", num(db.messages) + " / " + num(db.sessions), "时间轨道") +
    cell("向量维度", db.dim ? db.dim + "d" : "—", "pgvector") +
    cell("知识源", num(db.kb_sources), "每源至少 1 点") +
    cell("用户状态", num(db.user_state), "群人格 " + num(db.group_persona));
}

function renderMemory(d) {
  const out = document.getElementById("nebOut");
  if (!out) return;
  if (!nebState.built) {
    out.innerHTML = nebSkeleton();
    nebState.built = true;
  }
  nebState.data = d;
  nebWeights(d);
  nebPanel(d);
  nebDraw();
}

function logUrl() { return "api/logs?" + logParams(); }
function logReset() { logState.after = 0; logState.dirty = true; load(); }
async function logDownload() {
  // fetch + Blob：location.href 导航带不上 Authorization 头，Bearer 门禁下
  // 必然 401（REVIEW M7 复现实锤——旧实现页面里点了只会拿到 401）
  const f = document.getElementById("logFile").value || "agent.log";
  let r;
  try {
    r = await fetch("api/logs/download?file=" + encodeURIComponent(f),
      { headers: { "Authorization": "Bearer " + tok() } });
  } catch (e) { alert("下载失败：" + e); return; }
  if (!r.ok) { alert("下载失败：HTTP " + r.status); return; }
  const blob = await r.blob();
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = f;
  a.click();
  URL.revokeObjectURL(a.href);
}
function logCls(level) {
  if (level === "ERROR" || level === "CRITICAL") return "lv--err";
  if (level === "WARNING") return "lv--warn";
  return "";
}
async function renderLogs(d) {
  // 文件清单：随每次加载刷新（目录最多十几个文件，开销可忽略）
  let files = [];
  try {
    const fr = await fetch("api/logs/files", { headers: { "Authorization": "Bearer " + tok() } });
    files = (await fr.json()).files || [];
  } catch (e) { /* 清单失败不挡日志正文 */ }
  const sel = document.getElementById("logFile");
  const want = files.map(f => f.name).join("\u0000");
  if (sel.dataset.sig !== want) {
    sel.dataset.sig = want;
    sel.innerHTML = files.map(f =>
      "<option value=\"" + esc(f.name) + "\">" + esc(f.name) +
      (f.current ? "（当前）" : "") + " · " + num(f.size) + "B</option>").join("");
    if (!files.some(f => f.name === sel.value) && files.length) sel.value = files[0].name;
  }
  // incremental：入口处的 logState.after 是上一轮游标——>0 说明本次请求带了
  // after（自动刷新的增量轮询）。增量必须**追加**而非整体替换：否则勾了自动
  // 刷新后每 5s 只剩最近 5 秒的 0–2 行，历史窗口被冲掉（线上实测反馈）。
  // 服务端 reset=true（游标越过文件尺寸 = 轮转/截断）时必须整体替换：增量
  // 追加会把**新文件**的尾窗接在**旧文件**遗留行后面，两文件无缝混排
  // （REVIEW-3ce6e0a..de09478 L1）。
  const incremental = logState.after > 0 && !d.reset;
  logState.after = d.end_offset || 0;
  const out = document.getElementById("logOut");
  if (incremental) {
    out.querySelectorAll(".logph").forEach(el => el.remove());  // 清掉空态占位
    for (const x of d.lines || []) out.appendChild(logLineDiv(x));
    while (out.childElementCount > LOG_DOM_CAP) out.removeChild(out.firstElementChild);
  } else if ((d.lines || []).length) {
    out.replaceChildren(...(d.lines || []).map(logLineDiv));
  } else {
    out.innerHTML = '<div class="logph">（窗口内没有匹配的行）</div>';
  }
  const meta = document.getElementById("logMeta");
  const bits = [];
  bits.push(d.file + " · " + num(d.size) + "B");
  if (incremental) {
    bits.push("新增 " + num(d.returned) + " · 累计 " + num(out.childElementCount) + " 行");
  } else {
    bits.push("显示 " + num(d.returned) + " 行（" + num(d.start_offset) + "–" + num(d.end_offset) + "）");
  }
  if (d.truncated) bits.push("仅尾部窗口");
  if (d.reset) bits.push("⚠ 游标失效（文件已轮转），已回到尾部");
  if ((d.errors || []).length) bits.push("错误: " + d.errors.join("; "));
  meta.textContent = bits.join(" · ");
}

// 日志行 DOM：textContent 而非 innerHTML 拼接——日志正文天然不可信，
// 拼接 HTML 等于把日志内容当标记解析（XSS 面）。
const LOG_DOM_CAP = 3000;  // 追加模式的行数上限，防长时间挂机时 DOM 无界增长
function logLineDiv(x) {
  const div = document.createElement("div");
  div.className = logCls(x.level);
  div.textContent = x.ts + " " + x.level + " " + x.logger + ": " + x.msg;
  return div;
}

// 群发言统计（只读聚合数据：条数/名片快照/词频/小时直方图，无消息正文）
function statsRange(w) {
  return (w && w.start) ? (w.start + " ~ " + w.end) : "";
}
function statsWindowBody(g) {
  if (!g) return '<div class="row row__v--muted">无记录</div>';
  let inner = row("群友条数", num(g.window_total) + " 条 · " + num(g.users) + " 人");
  if ((g.top || []).length) {
    inner += '<div class="logmeta mono" style="margin:10px 0 4px">TOP ' + g.top.length + "</div>";
    for (const r of g.top) {
      const name = r.nickname
        ? esc(r.nickname) + ' <span class="mono" style="color:var(--muted)">' + esc(r.user_id) + "</span>"
        : '<span class="mono">' + esc(r.user_id) + "</span>";
      inner += row(name, num(r.msgs) + " 条 · " + r.pct + "%");
    }
  }
  if ((g.words || []).length) {
    const ws = g.words
      .map(x => esc(x.word) + '<em style="color:var(--muted);font-style:normal"> ×' + num(x.count) + "</em>")
      .join(" &nbsp;");
    inner += '<div class="logmeta mono" style="margin:10px 0 4px">高频词 TOP ' + g.words.length + "</div>" +
      '<div style="font-size:13px;line-height:2">' + ws + "</div>";
  }
  return inner;
}
// 「备份」标签：只读状态 + 历史列表；立即备份/删除/下载都要 TOTP 两段确认。
// 列表刻意不做全量校验（单份 183MB），校验是显式按钮。
function fmtBytes(n) {
  n = Number(n || 0);
  if (n >= 1024 * 1024 * 1024) return (n / 1024 / 1024 / 1024).toFixed(1) + " GB";
  if (n >= 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + " MB";
  if (n >= 1024) return (n / 1024).toFixed(1) + " KB";
  return n + " B";
}
function fmtTime(ts) {
  return ts ? new Date(ts * 1000).toLocaleString() : "—";
}
// ---------- 主动联系（nudge） ----------
const NUDGE_FIELDS = [
  ["enabled", "总开关", "bool"],
  ["targets", "目标（private:QQ，每行一个）", "lines"],
  ["quiet_start", "静默开始", "text"],
  ["quiet_end", "静默结束", "text"],
  ["late_night_after", "晚睡判定时刻", "text"],
  ["late_night_extra_seconds", "晚睡保护（秒）", "int"],
  ["min_idle_seconds", "活跃保护（秒）", "int"],
  ["first_min_seconds", "首条最小间隔（秒）", "int"],
  ["first_max_seconds", "首条最大间隔（秒）", "int"],
  ["second_delay_seconds", "第二条间隔（秒）", "int"],
  ["goodbye_after_days", "第几天告别", "int"],
  ["max_unanswered", "未回复上限", "int"],
  ["busy_pause_seconds", "「在忙」暂停（秒）", "int"],
  ["daily_cap_normal", "每日普通条数", "int"],
  ["max_daily_total", "每日总上限", "int"],
  ["max_chars", "正文字数上限", "int"],
  ["nickname", "称呼（留空=从长期事实取）", "text"],
  ["tick_seconds", "检查间隔（秒）", "int"],
  ["hot_topics", "热点监测", "bool"],
  ["hot_poll_hours", "热点轮询间隔（小时）", "int"],
  ["hot_tech_queries", "科技关键词（每行一个）", "lines"],
  ["hot_general_queries", "综合关键词（每行一个）", "lines"],
  ["hot_domain_terms", "领域词（每行一个）", "lines"],
  ["hot_major_terms", "重大词（每行一个）", "lines"],
  ["hot_banned_terms", "禁区词（每行一个）", "lines"],
  ["hot_source_blacklist", "来源黑名单（每行一个）", "lines"],
  ["hot_break_score", "爆点分数线", "int"],
  ["hot_candidate_score", "候选分数线", "int"],
  ["hot_override_score", "破例分数线", "int"],
  ["breaking_override_cap", "破例后总上限", "int"],
  ["hot_candidate_ttl_hours", "候选留存（小时）", "int"],
  ["hot_dedupe_days", "话题去重（天）", "int"],
  ["hot_break_dedupe_hours", "爆点去重（小时）", "int"],
  ["hot_max_results", "单次检索条数", "int"],
  ["hot_max_polls_per_day", "每日轮询上限", "int"],
  ["hot_tech_weight", "科技周权重", "text"],
  ["hot_general_weight", "综合周权重", "text"],
  ["memory_events", "记忆事件", "bool"],
  ["event_lookahead_days", "事件前瞻（天）", "int"],
  ["event_max_pending", "事件池上限", "int"],
  ["event_followup_hours", "事件追问间隔（小时）", "int"],
  ["event_words", "事件词（每行一个）", "lines"]
];

function nudgeField(key, label, kind, value) {
  const v = value === undefined || value === null ? "" : value;
  let input;
  if (kind === "bool") {
    input = '<select id="ng_' + key + '" class="sel"><option value="1"' + (v ? " selected" : "") +
      '>开</option><option value="0"' + (v ? "" : " selected") + '>关</option></select>';
  } else if (kind === "lines") {
    input = '<textarea id="ng_' + key + '" class="ta" rows="3">' + esc((Array.isArray(v) ? v : []).join("\n")) + "</textarea>";
  } else {
    input = '<input id="ng_' + key + '" class="fld" type="text" value="' + esc(v) + '">';
  }
  return '<div class="mfield"><span class="mfield__label">' + esc(label) + '</span>' + input + "</div>";
}

function nudgeCollect() {
  const cfg = {};
  for (const [key, , kind] of NUDGE_FIELDS) {
    const el = document.getElementById("ng_" + key);
    if (!el) continue;
    if (kind === "bool") cfg[key] = el.value === "1";
    else if (kind === "lines") cfg[key] = el.value.split("\n").map(x => x.trim()).filter(Boolean);
    else if (kind === "int") cfg[key] = Number(el.value) || 0;
    else cfg[key] = el.value.trim();
  }
  return cfg;
}

function nudgeFmtTs(ts) {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleString();
}

// ---------- 定时 ----------
let lastCron = null;
let cronCurrentId = "";
let cronCurrentDelete = false;

const CRON_FREQS = [
  ["once", "一次"], ["daily", "每天"], ["weekly", "每周指定星期"],
  ["weekdays", "工作日（周一至周五）"], ["weekends", "周末（周六日）"],
  ["odd", "单日（日期奇数）"], ["even", "双日（日期偶数）"],
  ["monthly", "每月指定日期"],
];
const CRON_WEEK = ["一", "二", "三", "四", "五", "六", "日"];

function renderCron(d) {
  lastCron = d;
  const jobs = d.jobs || [], rems = d.reminders || [];
  let h = '<div class="cnav">' +
    '<button class="btn btn--solid" onclick="openCronForm(null)"><span>+ 新建任务</span></button>' +
    '<span class="mono" style="color:var(--muted);font-size:11px">保存走两段确认 · 改前自动备份 · 审计留痕</span></div>';
  if ((d.errors || []).length) {
    h += panel("配置告警", null, d.errors.map(e =>
      '<div class="row row__v--muted">' + esc(e) + "</div>").join(""));
  }
  h += panel("自主任务", jobs.length + " 条", jobs.length
    ? jobs.map(cronJobRow).join("")
    : '<div class="row row__v--muted">暂无自主任务；新建后到点跑一轮对话并投递结果</div>');
  h += panel("提醒", rems.length + " 条", rems.length
    ? rems.map(cronRemRow).join("")
    : '<div class="row row__v--muted">暂无提醒</div>');
  document.getElementById("cronOut").innerHTML = h;
}

function cronJobRow(j) {
  const next = j.next_run_at_ms ? new Date(j.next_run_at_ms).toLocaleString() : "—";
  const last = j.last_status ? " · 上次 " + esc(j.last_status) : "";
  return '<div class="row"><span class="row__k">' + esc(j.name) +
    ' <span class="mono" style="color:var(--muted)">' + esc(j.id) + "</span></span>" +
    '<span class="row__v">' + (j.enabled ? chip("启用", "chip--ink") : chip("停用", "chip--hatch")) +
    ' · <span class="mono">' + esc(j.cron) + "</span> · " + esc(j.to) +
    " · 下次 " + esc(next) + last + "</span></div>" +
    '<div class="cnav" style="margin:-6px 0 12px">' +
    '<button class="btn" data-id="' + esc(j.id) + '" onclick="cronToggle(this.dataset.id,' +
      (j.enabled ? "false" : "true") + ')"><span>' + (j.enabled ? "停用" : "启用") + "</span></button>" +
    '<button class="btn" data-id="' + esc(j.id) + '" onclick="cronRun(this.dataset.id)"><span>试跑</span></button>' +
    '<button class="btn" data-id="' + esc(j.id) + '" onclick="openCronForm(this.dataset.id)"><span>编辑</span></button>' +
    '<button class="btn" data-id="' + esc(j.id) + '" onclick="cronDelete(\'agent_turn\',this.dataset.id)"><span>删除</span></button>' +
    "</div>";
}

function cronRemRow(r) {
  const next = r.next_run ? new Date(r.next_run * 1000).toLocaleString() : "—";
  return '<div class="row"><span class="row__k">' + esc(r.message || "提醒") + "</span>" +
    '<span class="row__v"><span class="mono">' + esc(r.kind === "cron" ? r.cron : "一次性") +
    "</span> · " + esc(r.target) + " · 下次 " + esc(next) + "</span></div>" +
    '<div class="cnav" style="margin:-6px 0 12px">' +
    '<button class="btn" data-id="' + esc(r.id) + '" onclick="openCronForm(this.dataset.id)"><span>编辑</span></button>' +
    '<button class="btn" data-id="' + esc(r.id) + '" onclick="cronDelete(\'reminder\',this.dataset.id)"><span>取消</span></button>' +
    "</div>";
}

function cronFreqChanged() {
  const v = document.getElementById("crFreq").value;
  const show = (id, on) => {
    const el = document.getElementById(id);
    if (el) el.style.display = on ? "" : "none";
  };
  show("crOnce", v === "once");
  show("crWeekly", v === "weekly");
  show("crMonthly", v === "monthly");
  show("crCustom", v === "custom");
  const time = document.getElementById("crTime");
  if (time) time.parentElement.style.display = v === "custom" ? "none" : "";
  cronTrustedChanged();
}

function cronTrustedChanged(user) {
  const t = document.getElementById("crTrusted");
  const w = document.getElementById("crOwnerWrap");
  if (w) w.style.display = t && t.checked ? "" : "none";
  // M3（REVIEW-e079b8d..3a3ce4a）：trusted 任务必须「先停用落盘，保存后手动
  // 启用」。cronCollect 恒回传 enabled 布尔（永不为 null），后端
  // `enabled is None → not trusted` 的默认分支在前端流程下永不触发——
  // 必须由前端真的把开关取消并禁用。仅用户勾选时联动（user=true）；
  // 表单初始化调用不带参：编辑既有 trusted+enabled 任务时如实显示其状态。
  const e = document.getElementById("crEnabled");
  if (user && e && t) {
    // 勾选 trusted 必须取消启用；取消 trusted 只恢复可编辑，不能把原先
    // 停用的任务悄悄激活。
    if (t.checked) e.checked = false;
    e.disabled = t.checked;
  }
}

function cronKindChanged() {
  const kind = document.getElementById("crKind");
  const reminder = kind && kind.value === "reminder";
  const t = document.getElementById("crTrusted");
  const e = document.getElementById("crEnabled");
  if (t) {
    t.disabled = !!reminder;
    if (reminder) t.checked = false;
  }
  if (e) {
    e.disabled = !!reminder;
    if (reminder) e.checked = true;
  }
  cronTrustedChanged();
}

function cronFormBody(f) {
  const sel = (v, cur) => (String(v) === String(cur) ? " selected" : "");
  const kindOpts = '<option value="agent_turn"' + sel("agent_turn", f.kind) +
    ">自主任务（到点跑一轮对话，可调工具）</option>" +
    '<option value="reminder"' + sel("reminder", f.kind) +
    ">提醒（固定文本，不走 LLM）</option>";
  const freqOpts = CRON_FREQS.map(x =>
    '<option value="' + x[0] + '"' + sel(x[0], f.freq) + ">" + x[1] + "</option>").join("");
  const week = CRON_WEEK.map((n, d) =>
    '<label style="margin-right:8px"><input type="checkbox" name="crWeek" value="' + d + '"' +
    ((f.weekdays || []).includes(d) ? " checked" : "") + "> " + n + "</label>").join("");
  const target = String(f.target || "private:");
  const sep = target.indexOf(":");
  const tk = sep > 0 ? target.slice(0, sep) : "private";
  const tid = sep > 0 ? target.slice(sep + 1) : "";
  return field("任务类型", '<select id="crKind" class="mfield__sel" onchange="cronKindChanged()">' + kindOpts + "</select>") +
    field("任务名称", '<input id="crName" class="mfield__input" maxlength="40" value="' +
      esc(f.name || "") + '">') +
    field("频率", '<select id="crFreq" class="mfield__sel" onchange="cronFreqChanged()">' +
      freqOpts + "</select>") +
    '<div id="crOnce" style="display:none">' +
      field("日期", '<input id="crDate" class="mfield__input" type="date" value="' +
        esc(f.date || "") + '">') + "</div>" +
    '<div id="crTimeWrap">' +
      field("时间", '<input id="crTime" class="mfield__input" type="time" value="' +
        esc(f.time || "09:00") + '">') + "</div>" +
    '<div id="crWeekly" style="display:none">' +
      field("星期", "<div>" + week + "</div>") + "</div>" +
    '<div id="crMonthly" style="display:none">' +
      field("每月几号", '<input id="crDay" class="mfield__input" type="number" min="1" max="31" value="' +
        esc(f.day || 1) + '">') + "</div>" +
    '<div id="crCustom" style="display:none">' +
      field("cron 表达式", '<input id="crCron" class="mfield__input mono" value="' +
        esc(f.cron || "") + '" placeholder="30 14 * * *">',
        "分 时 日 月 周；星期按 0=周一 … 6=周日（APScheduler 口径）") + "</div>" +
    field("任务内容", '<textarea id="crMessage" class="mfield__input" rows="4" maxlength="2000">' +
      esc(f.message || "") + "</textarea>",
      "自主任务写自然语言指令；提醒写固定文本（≤200 字）") +
    field("推送路由", '<div style="display:flex;gap:6px">' +
      '<select id="crTargetKind" class="mfield__sel" style="flex:0 0 110px">' +
        '<option value="private"' + sel("private", tk) + ">私聊</option>" +
        '<option value="group"' + sel("group", tk) + ">群聊</option></select>" +
      '<input id="crTargetId" class="mfield__input mono" value="' + esc(tid) +
        '" placeholder="QQ 号 / 群号"></div>') +
    field("执行权限", '<label><input type="checkbox" id="crTrusted" onchange="cronTrustedChanged(true)"' +
      (f.trusted ? " checked" : "") + '> trusted（超管权限执行）</label>',
      "trusted 可调 run_shell/db_query 等；新建时默认停用，需保存后手动启用") +
    '<div id="crOwnerWrap" style="display:none">' +
      field("执行身份 QQ", '<input id="crOwner" class="mfield__input mono" value="' +
        esc(f.owner || "") + '" placeholder="SUPERUSERS 里的 QQ">',
        "必须是 SUPERUSERS 成员；作为 cron 轮次的权限身份") + "</div>" +
    field("保存状态", '<label><input type="checkbox" id="crEnabled"' +
      (f.enabled ? " checked" : "") + "> 保存后立即启用</label>");
}

function openCronForm(id) {
  const d = lastCron || {};
  const owner = d.default_owner || "";
  let f = {
    id: "", kind: "agent_turn", name: "", freq: "daily", time: "09:00",
    date: "", weekdays: [0, 1, 2, 3, 4], day: 1, cron: "", message: "",
    target: "private:" + owner, trusted: false, owner: owner,
    enabled: true, delete_after_run: false,
  };
  if (id) {
    let hit = (d.jobs || []).find(x => x.id === id);
    if (hit) {
      f = {
        ...f, id: hit.id, kind: "agent_turn", name: hit.name, freq: "custom",
        cron: hit.cron, message: hit.message, target: hit.to,
        trusted: !!hit.trusted, owner: hit.owner || owner,
        enabled: !!hit.enabled, delete_after_run: !!hit.delete_after_run,
      };
    } else {
      hit = (d.reminders || []).find(x => String(x.id) === String(id));
      if (hit) {
        const once = hit.kind !== "cron";
        f = {
          ...f, id: String(hit.id), kind: "reminder", name: "提醒",
          freq: once ? "once" : "custom", cron: hit.cron || "",
          message: hit.message, target: hit.target, trusted: false,
          owner: owner, enabled: true, delete_after_run: once,
        };
        if (once && hit.next_run) {
          const dt = new Date(hit.next_run * 1000);
          const p = n => String(n).padStart(2, "0");
          f.date = dt.getFullYear() + "-" + p(dt.getMonth() + 1) + "-" + p(dt.getDate());
          f.time = p(dt.getHours()) + ":" + p(dt.getMinutes());
        }
      }
    }
  }
  cronCurrentId = f.id;
  cronCurrentDelete = !!f.delete_after_run;
  openModal(id ? "编辑定时任务" : "新建定时任务", cronFormBody(f), cronSubmit);
  cronKindChanged();
  cronFreqChanged();
  // 回填 trusted + 启用：cronFreqChanged 会按 trusted 收起 owner，这里恢复
  // 编辑态的启用勾选，避免「本来是启用任务，打开编辑框就被偷偷改成停用」。
  if (f.trusted) {
    const t = document.getElementById("crTrusted");
    if (t) t.checked = true;
    cronTrustedChanged();
    const e = document.getElementById("crEnabled");
    if (e) e.checked = !!f.enabled;
  }
}

function cronCollect() {
  const val = id => {
    const el = document.getElementById(id);
    return el ? el.value : "";
  };
  const checked = id => {
    const el = document.getElementById(id);
    return !!(el && el.checked);
  };
  const name = val("crName").trim();
  if (!name) throw new Error("任务名称不能为空");
  const msg = val("crMessage").trim();
  if (!msg) throw new Error("任务内容不能为空");
  const tid = val("crTargetId").trim();
  if (!/^[0-9]{5,12}$/.test(tid)) throw new Error("QQ 号/群号应为 5–12 位数字");
  return {
    id: cronCurrentId || "",
    kind: val("crKind"),
    name: name,
    freq: val("crFreq"),
    time: val("crTime"),
    date: val("crDate"),
    weekdays: Array.from(document.querySelectorAll("input[name=crWeek]:checked")).map(x => Number(x.value)),
    day: Number(val("crDay") || 0),
    cron: val("crCron"),
    message: msg,
    target: val("crTargetKind") + ":" + tid,
    trusted: checked("crTrusted"),
    owner: val("crOwner").trim(),
    enabled: checked("crEnabled"),
    delete_after_run: cronCurrentDelete,
  };
}

async function cronSubmit() {
  let payload;
  try {
    payload = cronCollect();
  } catch (e) {
    toast(String(e.message || e), "err");
    return;
  }
  const pv = await doPost("api/cron/preview", payload);
  if (pv.status !== 200) {
    toast("失败：" + (pv.data.detail || JSON.stringify(pv.data)), "err");
    return;
  }
  const p = pv.data.preview || {};
  const body = '<div class="mfield"><span class="mfield__label">' + esc(p.name) + "</span>" +
    '<div class="mfield__hint">' + (p.kind === "reminder" ? "提醒" : "自主任务") +
      " · " + esc(p.summary) + "</div>" +
    '<div class="mfield__hint mono">cron: ' + esc(p.cron) + " · 下次 " + esc(p.next_run_text) + "</div>" +
    '<div class="mfield__hint">投递 → ' + esc(p.target) +
      (p.trusted ? " · trusted（超管权限）" : "") +
      (p.enabled ? "" : " · 保存为停用") + "</div>" +
    (p.delete_after_run ? '<div class="mfield__hint">一次性任务：跑完自动停用</div>' : "") +
    "</div>";
  const ok = await confirmDialog("确认保存定时任务", body, "确认保存");
  if (!ok) return;
  const res = await doPost("api/cron/save", {
    payload: payload,
    confirm_token: pv.data.confirm_token,
    confirm_nonce: pv.data.confirm_nonce,
  });
  if (res.status !== 200) {
    toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err");
    return;
  }
  closeModal();
  toast("已保存：" + res.data.id);
  load();
}

async function cronToggle(id, enabled) {
  const ok = await confirmDialog(enabled ? "确认启用" : "确认停用",
    '<div class="mfield"><span class="mfield__label">' + esc(id) + "</span>" +
    '<div class="mfield__hint">' + (enabled ? "启用后到点自动执行。" : "停用后不再自动执行，可随时重新启用。") + "</div></div>",
    "确认");
  if (!ok) return;
  // M4：与 save 同机制——先 preview 拿 challenge，再带 challenge 写入
  const pv = await doPost("api/cron/preview",
    { action: "toggle", kind: "agent_turn", id: id, enabled: enabled });
  if (pv.status !== 200) {
    toast("失败：" + (pv.data.detail || JSON.stringify(pv.data)), "err");
    return;
  }
  const r = await doPost("api/cron/toggle", {
    kind: "agent_turn", id: id, enabled: enabled,
    confirm_token: pv.data.confirm_token, confirm_nonce: pv.data.confirm_nonce,
  });
  if (r.status !== 200) {
    toast("失败：" + (r.data.detail || JSON.stringify(r.data)), "err");
    return;
  }
  toast((enabled ? "已启用：" : "已停用：") + id);
  load();
}

async function cronRun(id) {
  const ok = await confirmDialog("确认试跑",
    '<div class="mfield"><span class="mfield__label">' + esc(id) + "</span>" +
    '<div class="mfield__hint">试跑会真实执行引擎/工具并投递结果，once 任务成功后会被停用。</div></div>',
    "确认试跑");
  if (!ok) return;
  const pv = await doPost("api/cron/preview", { action: "run", kind: "agent_turn", id: id });
  if (pv.status !== 200) {
    toast("失败：" + (pv.data.detail || JSON.stringify(pv.data)), "err");
    return;
  }
  const r = await doPost("api/cron/run", {
    id: id,
    confirm_token: pv.data.confirm_token, confirm_nonce: pv.data.confirm_nonce,
  });
  if (r.status !== 200) {
    toast("失败：" + (r.data.detail || JSON.stringify(r.data)), "err");
    return;
  }
  toast(r.data.message || ("试跑已发起：" + id));
}

async function cronDelete(kind, id) {
  const ok = await confirmDialog("确认删除",
    '<div class="mfield"><span class="mfield__label">' + esc(id) + "</span>" +
    '<div class="mfield__hint">删除后不可恢复，正在运行的任务不受影响。</div></div>',
    "确认删除");
  if (!ok) return;
  // M4：删除同走两段确认（challenge 绑定 kind+id）
  const pv = await doPost("api/cron/preview", { action: "delete", kind: kind, id: id });
  if (pv.status !== 200) {
    toast("失败：" + (pv.data.detail || JSON.stringify(pv.data)), "err");
    return;
  }
  const r = await doPost("api/cron/delete", {
    kind: kind, id: id,
    confirm_token: pv.data.confirm_token, confirm_nonce: pv.data.confirm_nonce,
  });
  if (r.status !== 200) {
    toast("失败：" + (r.data.detail || JSON.stringify(r.data)), "err");
    return;
  }
  toast("已删除：" + id);
  load();
}

function renderNudge(d) {
  const el = document.getElementById("nudgeView");
  if (!el) return;
  const cfg = d.config || {};
  const hot = d.hotspot || {};
  const targets = d.targets || [];
  const events = d.events || [];
  // 注意：这里不能先 el.innerHTML=… 再在后面覆盖——旧实现那段提示其实从来没显示过
  const offlineNote = d.available
    ? ""
    : '<div class="hint">服务未注册（启动时 targets 为空）：填好目标 QQ 保存后' +
      "还需要重启一次 bot 才会注册；之后改参数即时生效。未启用时不会给你发任何消息。</div>";
  const statusRows = targets.length ? targets.map(t =>
    row("目标 " + esc(t.target) + (t.enabled ? "" : "（已停用）"),
      "下次 " + nudgeFmtTs(t.next_run) + " ｜ 未回复 " + (t.unanswered || 0) +
      " ｜ 上次 " + esc(t.last_kind || "-") + " " + nudgeFmtTs(t.last_sent_at) +
      (t.last_skip_reason ? " ｜ 跳过原因 " + esc(t.last_skip_reason) : "") +
      (t.pause_until ? " ｜ 暂停至 " + nudgeFmtTs(t.pause_until) : "") +
      (t.paused_until_user ? " ｜ 等你先开口" : "") +
      (t.disabled_reason ? " ｜ 停用原因 " + esc(t.disabled_reason) : ""))
  ).join("") : row("目标", "还没有配置");

  const hotRows = hot.enabled
    ? row("热点", "本周 " + esc(hot.week || "-") + " ｜ 候选池 " + (hot.pending || 0) +
        "（爆点 " + (hot.breaking || 0) + "）｜ 今日轮询 " + (hot.polls_today || 0) +
        " ｜ 上次 " + nudgeFmtTs(hot.last_poll))
    : row("热点", "未开启（hot_topics=false）");

  const eventRows = events.length
    ? events.map(e => row(esc(e.kind || "-"), nudgeFmtTs(e.next_trigger || e.at) +
        (e.asked ? " ｜ 已问 " + e.asked + " 次" : ""))).join("")
    : row("记忆事件", "没有待问的事件");

  el.innerHTML = offlineNote +
    panel("状态", "每 5 秒自动刷新", statusRows + hotRows + eventRows) +
    '<div class="hatch"></div>' +
    panel("参数", "保存后下一次 tick 生效，改前自动备份",
      '<div class="grid2">' + NUDGE_FIELDS.map(([k, label, kind]) =>
        nudgeField(k, label, kind, cfg[k])).join("") + "</div>" +
      '<div class="actions"><button class="btn btn--solid" onclick="nudgeSave()"><span>保存</span></button>' +
      '<button class="btn" onclick="nudgeRun(\'normal\')"><span>立即试发一条</span></button>' +
      '<button class="btn" onclick="nudgeRun(\'goodbye\')"><span>试发告别</span></button></div>');
}

async function nudgeSave() {
  const payload = { config: nudgeCollect() };
  let res = await doPost("api/nudge/save", payload);
  if (res.status !== 200) { toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err"); return; }
  if (res.data.need_confirm) {
    const pv = res.data.preview || {};
    const ok = await confirmDialog("确认写入主动联系配置",
      '<div class="mfield"><span class="mfield__label">' + esc((pv.enabled ? "开启" : "关闭")) + "</span>" +
      '<div class="mfield__hint">目标 ' + esc((pv.targets || []).join(", ")) +
      " · 静默 " + esc(pv.quiet || "-") + " · 热点 " + (pv.hot_topics ? "开" : "关") +
      " · 事件 " + (pv.memory_events ? "开" : "关") + " · 上限 " + esc(pv.max_chars) + " 字</div></div>",
      "确认");
    if (!ok) return;
    res = await doPost("api/nudge/save", {
      ...payload,
      confirm_token: res.data.confirm_token,
      confirm_nonce: res.data.confirm_nonce,
    });
    if (res.status !== 200) { toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err"); return; }
  }
  await load();
  toast("已保存" + (res.data.backup ? "（旧配置已备份 " + esc(res.data.backup) + "）" : ""));
}

async function nudgeRun(kind) {
  const payload = { kind: kind };
  let res = await doPost("api/nudge/run", payload);
  if (res.status !== 200) { toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err"); return; }
  if (res.data.need_confirm) {
    const ok = await confirmDialog("确认：立即发一条",
      '<div class="mfield"><span class="mfield__label">' + esc(kind === "goodbye" ? "告别" : "普通搭话") + "</span>" +
      '<div class="mfield__hint">会立刻往你私聊发一条消息（忽略静默/晚睡/活跃保护）</div></div>', "发送");
    if (!ok) return;
    res = await doPost("api/nudge/run", {
      ...payload,
      confirm_token: res.data.confirm_token,
      confirm_nonce: res.data.confirm_nonce,
    });
    if (res.status !== 200) { toast("失败：" + (res.data.detail || JSON.stringify(res.data)), "err"); return; }
  }
  toast(String(res.data.result || "已触发"));
}

function renderBackup(d) {
  const el = document.getElementById("backupView");
  if (!el) return;
  const items = d.items || [];
  const job = d.job || {};
  const latest = d.latest;
  const disk = d.disk;
  const mirror = d.mirror || {};
  const stale = latest && latest.age_h > 30;
  const state = job.running
    ? chip("备份中…", "chip--hatch")
    : job.last_error
      ? chip("上次失败", "chip--alert")
      : chip("就绪", "chip--ink");
  const kindText = {
    pg_dump: "pg_dump",
    jsonl: "jsonl",
    pg_dump_encrypted: "pg_dump（age 加密）",
  };
  const rows = items.map(it => {
    const isLatest = latest && it.name === latest.name;
    const nameArg = esc(it.name);
    return '<div class="wrow"><span class="wk">' +
      '<b class="mono">' + nameArg + "</b> " +
      (isLatest ? chip("最新", "chip--ink") : "") +
      '<span style="color:var(--muted);font-size:11px">' +
        fmtTime(it.mtime) + " · " +
        esc(kindText[it.kind] || it.kind) + " · " + fmtBytes(it.bytes) +
        (it.has_sha256 ? " · sha256 ✓" : " · 无 sha256") +
      "</span></span>" +
      '<span style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">' +
        '<button class="btn" onclick="backupVerify(\'' + nameArg + '\')"><span>校验</span></button>' +
        '<button class="btn" onclick="backupDownload(\'' + nameArg + '\')"><span>下载</span></button>' +
        (d.write_enabled && !isLatest
          ? '<button class="btn" onclick="backupDelete(\'' + nameArg + '\')"><span>删除</span></button>'
          : "") +
      "</span></div>";
  }).join("");
  const mirrorText = mirror.configured
    ? '<span class="mono">' + esc(mirror.dir) + "</span>" +
      (mirror.readable ? "（可读）" : '<span style="color:var(--warn)">（不可读/未挂载）</span>')
    : "未配置";
  el.innerHTML =
    '<section class="sec">' + secHead("B1", "备份状态", "STATUS") +
      '<div class="sec__grid">' + panel("当前策略", d.enabled ? "自动备份已开启" : "自动备份已关闭",
        row("目录", '<span class="mono">' + esc(d.dir) + "</span>") +
        row("保留份数", num(d.keep)) +
        row("异地镜像", mirrorText) +
        row("最新备份", latest
          ? '<span class="mono">' + esc(latest.name) + "</span> · " + fmtTime(latest.mtime) +
            " · " + (stale
              ? '<span style="color:var(--warn)">' + latest.age_h + " 小时前</span>"
              : latest.age_h + " 小时前")
          : "—") +
        row("合计", items.length + " 份 · " + fmtBytes(d.totals ? d.totals.bytes : 0)) +
        row("磁盘剩余", disk ? fmtBytes(disk.free) + " / " + fmtBytes(disk.total) : "—") +
        '<div class="wrow" style="border-bottom:none"><span class="wk">' + state +
          (job.last_error
            ? '<span style="color:var(--muted);font-size:11px">' + esc(job.last_error) + "</span>"
            : "") +
        "</span>" +
        (d.write_enabled
          ? '<button class="btn btn--solid" onclick="backupRun()"' +
            (job.running ? " disabled" : "") + "><span>" +
            (job.running ? "备份中…" : "立即备份") + "</span></button>"
          : '<span class="row__v--muted" style="font-size:11px">写入未开启（AGENT_WEB_WRITE=1 + CIDR）</span>') +
        "</div>") + "</div></section>" +
    '<section class="sec">' + secHead("B2", "历史备份", "HISTORY") +
      '<div class="sec__grid">' + panel("本地备份文件", items.length + " 份",
        rows || '<div class="row row__v--muted">暂无备份</div>') +
      "</div></section>";
}
async function backupRun() {
  const r1 = await doPost("api/backup/run", {});
  if (r1.status !== 200) {
    toast("失败：" + (r1.data.detail || JSON.stringify(r1.data)), "err");
    return;
  }
  if (!r1.data.need_confirm) { toast("已开始备份"); load(); return; }
  const ok = await confirmDialog("确认：立即备份",
    '<div class="mfield"><span class="mfield__label">目标目录</span>' +
      '<div class="mfield__hint mono">' + esc(r1.data.dir) +
      " · 保留 " + esc(String(r1.data.keep)) + " 份</div></div>",
    "开始备份");
  if (!ok) return;
  const r2 = await doPost("api/backup/run", {
    confirm_token: r1.data.confirm_token,
    confirm_nonce: r1.data.confirm_nonce,
  });
  if (r2.status === 200 && r2.data.ok) { toast("备份任务已启动"); load(); }
  else toast("失败：" + (r2.data.detail || JSON.stringify(r2.data)), "err");
}
async function backupVerify(name) {
  toast("校验中：" + name);
  const r = await doPost("api/backup/verify", { name: name });
  if (r.status !== 200) {
    toast("失败：" + (r.data.detail || r.data.error || JSON.stringify(r.data)), "err");
    return;
  }
  if (r.data.ok) {
    toast("校验通过：" + name +
      (r.data.checksum === "verified" ? "（SHA256 一致）" : "（无可比对 sidecar）"));
  } else {
    toast("校验失败：" + (r.data.error || "未知原因"), "err");
  }
}
async function backupDelete(name) {
  const r1 = await doPost("api/backup/delete", { name: name });
  if (r1.status !== 200) {
    toast("失败：" + (r1.data.detail || JSON.stringify(r1.data)), "err");
    return;
  }
  const ok = await confirmDialog("确认：删除备份",
    '<div class="mfield"><span class="mfield__label mono">' + esc(name) + "</span>" +
      '<div class="mfield__hint">' + fmtBytes(r1.data.bytes) + " · " + fmtTime(r1.data.mtime) +
      "<br>删除后不可恢复（最新一份受保护，不能在这里删）</div></div>",
    "删除");
  if (!ok) return;
  const r2 = await doPost("api/backup/delete", {
    name: name,
    confirm_token: r1.data.confirm_token,
    confirm_nonce: r1.data.confirm_nonce,
  });
  if (r2.status === 200 && r2.data.ok) { toast("已删除：" + name); load(); }
  else toast("失败：" + (r2.data.detail || JSON.stringify(r2.data)), "err");
}
async function backupDownload(name) {
  const r1 = await doPost("api/backup/download", { name: name });
  if (r1.status !== 200) {
    toast("失败：" + (r1.data.detail || JSON.stringify(r1.data)), "err");
    return;
  }
  if (!r1.data.need_confirm) { toast("该文件不需要确认？", "err"); return; }
  const ok = await confirmDialog("确认：下载备份",
    '<div class="mfield"><span class="mfield__label mono">' + esc(name) + "</span>" +
      '<div class="mfield__hint">' + fmtBytes(r1.data.bytes) + " · " + fmtTime(r1.data.mtime) +
      "<br>该文件包含聊天记录、知识库与人格数据，请妥善保管。</div></div>",
    "下载");
  if (!ok) return;
  // 第二段只回 JSON（一次性票据），文件由浏览器原生 GET 流式下载：
  // 旧实现 fetch→Blob→a.click() 会把整个备份读进内存，183MB 在手机/内嵌
  // 浏览器上会静默失败（2026-10-25 线上：200 后没有任何下载拉起）。
  let resp;
  try {
    resp = await fetch("api/backup/download", {
      method: "POST",
      headers: { "Content-Type": "application/json", "Authorization": "Bearer " + tok() },
      body: JSON.stringify({
        name: name,
        confirm_token: r1.data.confirm_token,
        confirm_nonce: r1.data.confirm_nonce,
      }),
    });
  } catch (e) {
    toast("下载失败：" + e, "err");
    return;
  }
  let data = {};
  try { data = await resp.json(); } catch (e) { data = {}; }
  if (!resp.ok || !data.ok) {
    toast("失败：" + (data.detail || resp.status), "err");
    return;
  }
  const a = document.createElement("a");
  a.href = data.download_url;
  a.download = name;
  document.body.appendChild(a); a.click(); a.remove();
  toast("已开始下载：" + name);
}
function renderStats(d) {
  const out = document.getElementById("statsOut");
  if (!d || !d.enabled) {
    out.innerHTML = '<div class="sec">' + secHead("05", "群聊发言统计", "GROUP STATS") +
      '<div class="panel"><div class="panel__bd">' +
      row("状态", "未开启（AGENT_GROUP_STATS=0）") + "</div></div></div>";
    return;
  }
  const wins = (d.windows && d.windows.length) ? d.windows : [
    { key: "last", label: "上周", start: (d.window || {}).start, end: (d.window || {}).end, groups: d.groups || [] },
  ];
  const lastW = wins.find(x => x.key === "last") || wins[0] || {};
  const curW = wins.find(x => x.key === "current") || wins[1] || {};
  // 两周边并集：某群只在其中一周出现也要显示（另一侧标"无记录"）
  const byGroup = new Map();
  wins.forEach(w => (w.groups || []).forEach(g => {
    if (!byGroup.has(g.group_id)) byGroup.set(g.group_id, {});
    byGroup.get(g.group_id)[w.key] = g;
  }));
  let html = '<div class="sec">' + secHead("05", "群聊发言统计", "GROUP STATS") +
    '<div class="logmeta mono">上周 ' + esc(statsRange(lastW)) +
    " · 本周（进行中）" + esc(statsRange(curW)) +
    " · 数据每 flush 周期聚合（见 AGENT_GROUP_STATS_FLUSH_SECONDS）</div>";
  if (d.error) {
    html += '<div class="logmeta mono">部分数据读取失败：' + esc(d.error) + "</div>";
  }
  if (!byGroup.size) {
    html += '<div class="panel"><div class="panel__bd">' +
      row("数据", "上周与本周都没有任何群的发言记录") + "</div></div>";
  }
  for (const [gid, pair] of byGroup) {
    html += '<div class="sec__grid" style="margin-top:12px">' +
      panel("群 " + esc(gid) + " · 上周", esc(statsRange(lastW)),
        statsWindowBody(pair.last)) +
      panel("群 " + esc(gid) + " · 本周（进行中）", esc(statsRange(curW)),
        statsWindowBody(pair.current)) +
      "</div>";
  }
  html += "</div>";
  out.innerHTML = html;
}
// 支持 ?view=settings 深链（tab 名不是机密，放 query 无妨；token 仍只走 #fragment）
const _initialView = new URLSearchParams(location.search).get("view");
setView(["overview", "settings", "model", "persona", "backup", "stats", "logs"].includes(_initialView) ? _initialView : "overview");
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && document.getElementById("modalMask")) {
    // 有未保存修改的编辑框不随 ESC 关闭（同点蒙层禁用的一致口径：modal 只
    // 经按钮关闭；ESC 对纯确认框仍是快捷取消——那没有可丢的内容）
    if (_modalDirty()) toast("有未保存的修改：请先保存，或点「取消」丢弃", "warn");
    else closeModal();
  }
});
gateInput(); // 浏览器自动填充不保证触发 input 事件：启动时对齐一次提交按钮的可用态
load();
setInterval(load, 5000);
</script>
</body>
</html>"""


def _persona_manager():
    """driver 上共享的 PersonaManager；未初始化返回 None（页面降级提示）。"""
    try:
        from nonebot import get_driver

        return getattr(get_driver(), "_agent_persona_manager", None)
    except Exception:
        return None


def _memory_store():
    """driver 上共享的 MemoryStore（群人格读写）；未初始化返回 None。"""
    try:
        from nonebot import get_driver

        return getattr(get_driver(), "_agent_memory", None)
    except Exception:
        return None


# ---------- 记忆星云（只读聚合面） ----------
# 为什么单独开一条路由而不是塞进 build_overview：星云要扫 4 万行知识块计数，
# 放进 5 s 轮询的总览会把首屏拖慢；这里独立缓存 + 手动 refresh。
_NEBULA_TTL = 60.0
_NEBULA_PER_SOURCE = 40
_NEBULA_MAX_CHUNKS = 3000
_nebula_cache: dict[str, Any] = {"at": 0.0, "value": None}


def _nebula_empty(reason: str) -> dict:
    """降级形状与正常响应**同构**（前端只写一套渲染），差别只在 errors。"""
    return {
        "generated_at": time.time(),
        "cache_ttl": _NEBULA_TTL,
        "tiers": [],
        "clusters": [],
        "points": [],
        "sampling": {
            "per_source_limit": _NEBULA_PER_SOURCE,
            "max_chunks": _NEBULA_MAX_CHUNKS,
            "shown": 0,
        },
        "db": dict.fromkeys(
            (
                "facts",
                "kb_chunks",
                "kb_sources",
                "messages",
                "sessions",
                "user_state",
                "group_persona",
                "dim",
            ),
            0,
        ),
        "errors": [reason],
    }


async def build_nebula(refresh: bool = False) -> dict:
    """记忆星云数据。**只出计数与布局**——正文/向量/群号一律不进响应体。

    任何失败都降级成 ``_nebula_empty[...]``（HTTP 仍 200）：星云是观赏面，
    不该因为一次聚合超时就让整个后台看起来坏了。
    """
    from agentcore.memory.nebula import build_payload

    now = time.monotonic()
    cached = _nebula_cache["value"]
    if not refresh and cached is not None and now - _nebula_cache["at"] < _NEBULA_TTL:
        return cached

    store = _memory_store()
    if store is None:
        return _nebula_empty("memory_store_unavailable")
    try:
        inventory = await store.nebula_inventory(
            per_source_limit=_NEBULA_PER_SOURCE, max_chunks=_NEBULA_MAX_CHUNKS
        )
        payload = build_payload(
            inventory,
            cache_ttl=_NEBULA_TTL,
            per_source_limit=_NEBULA_PER_SOURCE,
            max_chunks=_NEBULA_MAX_CHUNKS,
        )
    except Exception as exc:
        logger.warning("nebula build failed: %s", type(exc).__name__)
        return _nebula_empty(f"nebula_unavailable:{type(exc).__name__}")

    _nebula_cache["at"] = now
    _nebula_cache["value"] = payload
    return payload


def _nebula_user_label(uid: str) -> str:
    """与 ``agentcore.memory.nebula._short_hash`` 同一算法：详情里的用户标签
    必须和图上簇标签对得上，否则用户不知道点的是谁。"""
    h = hashlib.blake2b(str(uid).encode("utf-8"), digest_size=8).hexdigest()
    return "用户 #" + h[:4]


async def build_nebula_item(kind: str, item_id: int) -> dict | None:
    """星云点选详情：**这是 web 面唯一的记忆正文出口**。

    聚合面（``build_nebula``）不含正文，点开某个点时才会走到这里。因此这里
    必须自己承担三道责任：kind 白名单、QQ 号不进响应体、审计留痕（只记
    kind + id，不记内容——``diagnostics`` 的纪律就是不存正文）。
    """
    if kind not in ("fact", "kb", "session"):
        return None
    store = _memory_store()
    if store is None:
        return None
    try:
        item = await store.nebula_item(kind, int(item_id))
    except Exception as exc:
        logger.warning("nebula item failed: %s", type(exc).__name__)
        return None
    if item is None:
        return None
    try:
        from agentcore import diagnostics

        # 字段不能叫 kind：record(kind, **fields) 的形参就是 kind，重名会
        # TypeError 并被下面的 except 吞掉（审计静默失效，用例已锁）
        diagnostics.record("nebula_item_viewed", entry=kind, item_id=int(item_id))
    except Exception:
        pass  # 审计失败不得挡住用户看自己的记忆
    uid = item.pop("user_id", None)
    if uid:
        item["user_label"] = _nebula_user_label(str(uid))
    return item


def _mount_core_routes(app, _auth) -> None:
    """只读路由：页面/总览/备份状态/设置/群统计/日志/人格/nudge。"""

    # 认证依赖放 decorator 的 dependencies=（而非参数默认值）：既是 FastAPI
    # 对"只做鉴权的依赖"的惯用法，也避开 bugbear B008。
    #
    # **页面故意不挂 _auth**：它只是登录表单 + JS，本身零机密。若连页面也锁，
    # 未认证用户拿到的就是 401 JSON，永远看不到输入框（鸡生蛋，线上实测）。
    # 数据面（api/overview）仍然强制鉴权。
    @app.get(f"{PREFIX}/", response_class=HTMLResponse)
    async def _page() -> HTMLResponse:
        return HTMLResponse(_PAGE)

    # ---- 登录/登出：原始 web token 唯一能敲的门 ----
    # 无鉴权依赖（本来就用来换会话）；IP 白名单同样约束登录，否则白名单形同
    # 虚设。写面开启时 token + TOTP 双要素；只读部署维持纯 token（2FA 的
    # 引入动机就是保护写面，别给只读部署平添取码负担）。
    @app.post(f"{PREFIX}/api/login")
    async def _login(request: Request) -> JSONResponse:
        from agentcore.diagnostics import record as _record

        ip = _client_ip(request)
        now = int(time.time())
        # 线3-L3（REVIEW-63f9444..858afcc）：失败 IP 键的过期清理（对照
        # _used_confirms 的 stale 清理），防 IPv6 轮换/伪造源下键无界增长
        stale = [
            k
            for k, v in _login_fails.items()
            if v and max(v) <= now - _LOGIN_FAIL_WINDOW_S
        ]
        for k in stale:
            _login_fails.pop(k, None)
            _login_lock_notified.discard(k)
        if not _ip_allowed(ip):
            raise HTTPException(status_code=403, detail="source ip not allowed")

        def _fail_list() -> list:
            fails = [
                t for t in _login_fails.get(ip, []) if t > now - _LOGIN_FAIL_WINDOW_S
            ]
            _login_fails[ip] = fails
            return fails

        header = request.headers.get("authorization") or ""
        supplied = header[7:].strip() if header[:7].lower() == "bearer " else ""
        token = _web_token()
        token_ok = bool(
            supplied
            and supplied.isascii()
            and token
            and secrets.compare_digest(supplied, token)
        )
        # 线3-L2：无效 token 也计数限速（旧实现可线速刷且逐笔进 recent 面板
        # 刷屏）；锁定（15 分钟 5 次）后统一 429，不再逐笔 record。
        # M10：登录失败/锁定审计必须带来源 IP——锁定本按 IP 记账，事件不带
        # IP 等于取证断链。
        if len(_fail_list()) >= _LOGIN_FAIL_LIMIT:
            # 已在锁定态：静默 429（线3-L2）。首次进入锁定态的那一次记取证
            # 事件（H4 语义不变），后续尝试不再逐笔 record。
            if ip not in _login_lock_notified:
                _login_lock_notified.add(ip)
                _record("web_login", ok=False, reason="locked", source_ip=ip)
            raise HTTPException(status_code=429, detail="too_many_attempts")
        if not token_ok:
            _fail_list().append(now)
            _record("web_login", ok=False, reason="invalid_token", source_ip=ip)
            raise HTTPException(status_code=401, detail="invalid token")
        if _write_enabled():
            try:
                payload = await request.json()
            except Exception:
                payload = {}
            code = str((payload or {}).get("totp_code") or "").strip()
            if not code:
                # 没填码不算失败尝试（不计数），只提示需要 2FA
                raise HTTPException(status_code=401, detail="totp_required")
            from agentcore import totp

            if not totp.verify(totp.load_or_create_secret(), code):
                _fail_list().append(now)
                _record("web_login", ok=False, reason="totp_invalid", source_ip=ip)
                raise HTTPException(status_code=401, detail="totp_invalid")
        # 成功登录不进事件流：每次打开页面都会登一次，recent() 面板容量
        # 有限，日常登录会盖掉真正要看的异常（失败/锁定仍记，那是取证信号）。
        # 成功即清零失败计数（含只读部署——旧实现只在写面分支清，typo 几次
        # 后哪怕改对了也会被自己的残留计数锁进 429）。
        _login_fails.pop(ip, None)
        _login_lock_notified.discard(ip)
        sid, ttl = _create_session(ip)
        return JSONResponse({"session": sid, "expires_in": ttl})

    @app.post(f"{PREFIX}/api/logout", dependencies=[Depends(_auth)])
    async def _logout(request: Request) -> JSONResponse:
        header = request.headers.get("authorization") or ""
        supplied = header[7:].strip() if header[:7].lower() == "bearer " else ""
        _sessions.pop(supplied, None)
        return JSONResponse({"ok": True})

    @app.get(f"{PREFIX}/api/overview", dependencies=[Depends(_auth)])
    async def _overview() -> JSONResponse:
        return JSONResponse(await build_overview())

    # 记忆星云：只读聚合 + 确定性布局；refresh=1 绕过 60 s 缓存（手动刷新按钮）
    @app.get(f"{PREFIX}/api/memory/nebula", dependencies=[Depends(_auth)])
    async def _nebula(refresh: int = 0) -> JSONResponse:
        return JSONResponse(await build_nebula(bool(refresh)))

    # 记忆星云·单条详情：点开某个点时才走这里（聚合面不含正文）
    @app.get(f"{PREFIX}/api/memory/nebula/item", dependencies=[Depends(_auth)])
    async def _nebula_item(kind: str = "", id: int = 0) -> JSONResponse:
        item = await build_nebula_item(kind, id)
        if item is None:
            raise HTTPException(status_code=404, detail="not_found")
        return JSONResponse(item)

    # ---- 备份面（只读 + 显式动作；下载含聊天明文，必须 TOTP 两段确认）----
    @app.get(f"{PREFIX}/api/backup", dependencies=[Depends(_auth)])
    async def _backup_status() -> JSONResponse:
        return JSONResponse(await build_backup())

    @app.post(f"{PREFIX}/api/backup/verify", dependencies=[Depends(_auth)])
    async def _backup_verify(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception as e:
            raise HTTPException(status_code=422, detail="invalid json") from e
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="not_an_object")
        name = str(payload.get("name") or "")
        cfg = _backup_settings()
        path = _find_backup(_resolve_dir(cfg["dir"]), name)
        if path is None:
            raise HTTPException(status_code=404, detail="backup_not_found")
        if _verify_lock.locked():
            raise HTTPException(status_code=409, detail="verify_running")
        async with _verify_lock:
            from agentcore.backup import verify_backup

            result = await asyncio.to_thread(verify_backup, path)
        from agentcore.diagnostics import record as _record

        _record("backup_verify", name=name, ok=bool(result.get("ok")))
        return JSONResponse({"name": name, **result})

    @app.post(f"{PREFIX}/api/backup/download", dependencies=[Depends(_auth)])
    async def _backup_download(request: Request) -> Any:
        try:
            payload = await request.json()
        except Exception as e:
            raise HTTPException(status_code=422, detail="invalid json") from e
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="not_an_object")
        name = str(payload.get("name") or "")
        cfg = _backup_settings()
        path = _find_backup(_resolve_dir(cfg["dir"]), name)
        if path is None:
            raise HTTPException(status_code=404, detail="backup_not_found")
        token = str(payload.get("confirm_token") or "")
        nonce = str(payload.get("confirm_nonce") or "")
        if not token or not nonce:
            nonce = secrets.token_hex(8)
            st = path.stat()
            return JSONResponse(
                {
                    "need_confirm": True,
                    "confirm_token": _confirm_token(
                        nonce, f"backup:download:{name}", name
                    ),
                    "confirm_nonce": nonce,
                    "expires_in": _WRITE_WINDOW,
                    "name": name,
                    "bytes": st.st_size,
                    "mtime": st.st_mtime,
                }
            )
        err = _consume_confirm(
            nonce,
            token,
            f"backup:download:{name}",
            name,
        )
        if err:
            raise HTTPException(status_code=400, detail=err)
        # 第二段再查一次白名单：第一段到确认之间文件可能已被删/替换。
        path = _find_backup(_resolve_dir(cfg["dir"]), name)
        if path is None:
            raise HTTPException(status_code=404, detail="backup_not_found")
        # 不再在本响应里回文件体：发一次性票据，由浏览器原生 GET 下载。
        ticket = _issue_download_ticket(name, _client_ip(request))
        resp = JSONResponse(
            {
                "ok": True,
                "name": name,
                "bytes": path.stat().st_size,
                "download_url": f"{PREFIX}/api/backup/download/file",
                "expires_in": _DOWNLOAD_TICKET_TTL,
            }
        )
        resp.set_cookie(
            _DOWNLOAD_COOKIE,
            ticket,
            max_age=_DOWNLOAD_TICKET_TTL,
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https"
            or (request.headers.get("x-forwarded-proto") or "").lower() == "https",
            path=f"{PREFIX}/api/backup",
        )
        return resp

    @app.get(f"{PREFIX}/api/backup/download/file")
    async def _backup_download_file(request: Request) -> Any:
        """一次性票据换文件流：浏览器原生导航下载，不经过 JS Blob。

        故意不加 ``Depends(_auth)``——导航带不上 Authorization 头。票据本身
        由已鉴权会话内确认过的 POST 下发（HttpOnly/单次/90s/绑定文件名与 IP），
        这里仍复核 CIDR 白名单。
        """
        ip = _client_ip(request)
        no_store = {"Cache-Control": "no-store"}
        if not _ip_allowed(ip):
            raise HTTPException(
                status_code=403,
                detail="source ip not allowed",
                headers=no_store,
            )
        ticket = request.cookies.get(_DOWNLOAD_COOKIE) or ""
        name = _consume_download_ticket(ticket, ip) if ticket else None
        if not name:
            raise HTTPException(
                status_code=403,
                detail="download_ticket_invalid",
                headers=no_store,
            )
        path = _find_backup(_resolve_dir(_backup_settings()["dir"]), name)
        if path is None:
            raise HTTPException(
                status_code=404,
                detail="backup_not_found",
                headers=no_store,
            )
        from agentcore.diagnostics import record as _record

        _record(
            "backup_download",
            name=name,
            bytes=path.stat().st_size,
            source_ip=ip,
        )
        resp = FileResponse(
            path,
            media_type="application/octet-stream"
            if name.endswith(".age")
            else "application/gzip",
            filename=name,
            headers={"Cache-Control": "no-store"},
        )
        resp.delete_cookie(_DOWNLOAD_COOKIE, path=f"{PREFIX}/api/backup")
        return resp

    @app.get(f"{PREFIX}/api/settings", dependencies=[Depends(_auth)])
    async def _settings() -> JSONResponse:
        return JSONResponse(await build_settings())

    @app.get(f"{PREFIX}/api/group-stats", dependencies=[Depends(_auth)])
    async def _group_stats() -> JSONResponse:
        return JSONResponse(await build_group_stats())

    @app.get(f"{PREFIX}/api/logs/files", dependencies=[Depends(_auth)])
    async def _log_files() -> JSONResponse:
        return JSONResponse(list_log_files())

    @app.get(f"{PREFIX}/api/logs", dependencies=[Depends(_auth)])
    async def _logs(
        file: str = "agent.log",
        bytes: int | None = Query(default=None, alias="bytes"),
        after: int = 0,
        level: str = "",
        module: str = "",
        grep: str = "",
    ) -> JSONResponse:
        if len(grep) > _LOG_GREP_MAX:
            raise HTTPException(status_code=400, detail="grep too long")
        levels = tuple(
            lv
            for lv in (x.strip().upper() for x in level.split(","))
            if lv in _LOG_LEVELS
        )
        return JSONResponse(
            read_log_window(
                file,
                window=bytes if bytes else _LOG_WINDOW_DEFAULT,
                after=after,
                levels=levels,
                module=module.strip()[:80],
                grep=grep.strip(),
            )
        )

    @app.get(f"{PREFIX}/api/logs/download", dependencies=[Depends(_auth)])
    async def _log_download(file: str = "agent.log"):
        safe = _safe_log_name(file)
        if safe is None:
            raise HTTPException(status_code=400, detail="invalid log file name")
        path = _log_dir() / safe
        if not path.is_file():
            raise HTTPException(status_code=404, detail="log file not found")
        size = path.stat().st_size
        if size > _LOG_DOWNLOAD_MAX:
            raise HTTPException(
                status_code=400,
                detail=f"log file too large: {size} bytes",
            )
        # 下载是显著动作且含消息正文：留审计（只记文件名与字节数）
        from agentcore.diagnostics import record as _record

        _record("logs_downloaded", file=safe, size=size)
        return FileResponse(
            path,
            filename=safe,
            media_type="text/plain; charset=utf-8",
        )

    @app.get(f"{PREFIX}/api/personas", dependencies=[Depends(_auth)])
    async def _personas() -> JSONResponse:
        pm = _persona_manager()
        mem = _memory_store()
        items = []
        for p in pm.list() if pm is not None else []:
            try:
                mtime = Path(p.file).stat().st_mtime
            except OSError:
                mtime = None
            items.append(
                {
                    "name": p.name,
                    "description": p.description,
                    "default": p.default,
                    "mtime": mtime,
                }
            )
        groups: list[dict] = []
        known: set[str] = set()
        if mem is not None:
            try:
                gp = await mem.list_group_personas()
                groups = [
                    {"group_id": g, "persona": per} for g, per in sorted(gp.items())
                ]
            except Exception:
                groups = []
            try:
                known.update(await mem.list_known_group_ids())
            except Exception:
                pass
        # 群统计白名单里的群也作为建议（可能还没有会话记录）
        try:
            from agentcore.groupstats.config import allowed_groups

            known.update(allowed_groups())
        except Exception:
            pass
        return JSONResponse(
            {
                "personas": items,
                "dir": str(pm.dir) if pm is not None else None,
                "write_enabled": _write_enabled(),
                "group_personas": groups,
                "known_groups": sorted(known),
            }
        )

    @app.get(f"{PREFIX}/api/personas/detail/{{name}}", dependencies=[Depends(_auth)])
    async def _persona_detail(name: str) -> JSONResponse:
        pm = _persona_manager()
        # get 内部过 _NAME_RE：非法名（含路径字符）直接 None → 404，不碰盘
        p = pm.get(name) if pm is not None else None
        if p is None:
            raise HTTPException(status_code=404, detail="persona_not_found")
        return JSONResponse(
            {
                "name": p.name,
                "description": p.description,
                "default": p.default,
                "body": p.body,
            }
        )

    # ---- 主动联系（nudge）只读状态：与 overview/backup 同口径，不随写面门禁 ----
    @app.get(f"{PREFIX}/api/nudge", dependencies=[Depends(_auth)])
    async def _nudge_status() -> JSONResponse:
        return JSONResponse(await build_nudge())


def _mount_backup_write_routes(app, _auth) -> None:
    """备份写面：立即备份 / 删除（两段确认 + TOTP + 审计）。"""

    @app.post(f"{PREFIX}/api/backup/run", dependencies=[Depends(_auth)])
    async def _backup_run(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception as e:
            raise HTTPException(status_code=422, detail="invalid json") from e
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="not_an_object")
        token = str(payload.get("confirm_token") or "")
        nonce = str(payload.get("confirm_nonce") or "")
        cfg = _backup_settings()
        if not token or not nonce:
            nonce = secrets.token_hex(8)
            return JSONResponse(
                {
                    "need_confirm": True,
                    "confirm_token": _confirm_token(nonce, "backup:run", ""),
                    "confirm_nonce": nonce,
                    "expires_in": _WRITE_WINDOW,
                    "dir": cfg["dir"],
                    "keep": cfg["keep"],
                    "mirror_dir": cfg["mirror_dir"],
                }
            )
        err = _consume_confirm(nonce, token, "backup:run", "")
        if err:
            raise HTTPException(status_code=400, detail=err)
        db_url = (os.getenv("DATABASE_URL") or "").strip()
        if not db_url:
            raise HTTPException(status_code=409, detail="database_url_missing")
        async with _backup_op_lock:
            if _backup_job["running"]:
                raise HTTPException(status_code=409, detail="backup_running")
            _backup_job.update(
                running=True,
                started_at=time.time(),
                last=None,
                last_error=None,
            )

        from agentcore.backup import backup_database

        async def _job() -> None:
            try:
                result = await backup_database(
                    db_url,
                    cfg["dir"],
                    keep=cfg["keep"],
                    mirror_dir=cfg["mirror_dir"] or None,
                )
                _backup_job["last"] = {
                    "name": Path(str(result.get("path") or "")).name,
                    "strategy": result.get("strategy"),
                    "bytes": result.get("bytes"),
                    "pruned": result.get("pruned"),
                    "mirrored": result.get("mirrored"),
                }
            except Exception as e:
                # 不吞：前端从 last_error 看到原因；文件锁/DB 故障都走这里
                _backup_job["last_error"] = f"{type(e).__name__}: {e}"[:300]
                logger.exception("web manual backup failed")
            finally:
                _backup_job["running"] = False

        _backup_job["_task"] = asyncio.create_task(_job())
        from agentcore.diagnostics import record as _record

        _record(
            "backup_run",
            dir=cfg["dir"],
            keep=cfg["keep"],
            source_ip=request.client.host if request.client else "",
            confirm_nonce=nonce,
        )
        return JSONResponse({"ok": True, "job": "running"})

    @app.post(f"{PREFIX}/api/backup/delete", dependencies=[Depends(_auth)])
    async def _backup_delete(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception as e:
            raise HTTPException(status_code=422, detail="invalid json") from e
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="not_an_object")
        name = str(payload.get("name") or "")
        cfg = _backup_settings()
        directory = _resolve_dir(cfg["dir"])
        path = _find_backup(directory, name)
        if path is None:
            raise HTTPException(status_code=404, detail="backup_not_found")
        token = str(payload.get("confirm_token") or "")
        nonce = str(payload.get("confirm_nonce") or "")
        if not token or not nonce:
            st = path.stat()
            nonce = secrets.token_hex(8)
            return JSONResponse(
                {
                    "need_confirm": True,
                    "confirm_token": _confirm_token(
                        nonce, f"backup:delete:{name}", name
                    ),
                    "confirm_nonce": nonce,
                    "expires_in": _WRITE_WINDOW,
                    "name": name,
                    "bytes": st.st_size,
                    "mtime": st.st_mtime,
                }
            )
        err = _consume_confirm(
            nonce,
            token,
            f"backup:delete:{name}",
            name,
        )
        if err:
            raise HTTPException(status_code=400, detail=err)
        async with _backup_op_lock:
            items = _backup_items(directory)
            if not items:
                raise HTTPException(status_code=404, detail="backup_not_found")
            if items[0]["name"] == name:
                # 最新一份是恢复能力的最后底线，删除必须走 SSH/CLI
                raise HTTPException(status_code=409, detail="latest_protected")
            path = _find_backup(directory, name)
            if path is None:
                raise HTTPException(status_code=404, detail="backup_not_found")
            size = path.stat().st_size
            path.unlink()
            Path(f"{path}.sha256").unlink(missing_ok=True)
        from agentcore.diagnostics import record as _record

        _record(
            "backup_delete",
            name=name,
            bytes=size,
            source_ip=request.client.host if request.client else "",
            confirm_nonce=nonce,
        )
        return JSONResponse({"ok": True, "name": name})


def _mount_cron_write_routes(app, _auth) -> None:
    """「定时」页写面：预览 / 保存 / 启停 / 删除 / 试跑（两段确认 + 审计）。"""

    def _superusers() -> set[str]:
        from agentcore.workspace.utils import load_superusers

        return load_superusers()

    def _store():
        try:
            from nonebot import get_driver

            return getattr(get_driver(), "_agent_memory", None)
        except Exception:
            # 测试/只读装配下没有 driver：提醒面降级为空列表，不影响任务面
            return None

    async def _read_json(request: Request) -> dict:
        try:
            payload = await request.json()
        except Exception as e:
            raise HTTPException(status_code=422, detail="invalid json") from e
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="not_an_object")
        return payload

    def _bound(item: dict) -> str:
        # challenge 绑定**规范化后**的完整字段：确认框看到的值 = 实际落盘值
        return json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)

    @app.get(f"{PREFIX}/api/cron", dependencies=[Depends(_auth)])
    async def _cron_list() -> JSONResponse:
        try:
            data = await cron_web.list_all(_store())
        except cron_web.CronWebError as e:
            raise HTTPException(status_code=500, detail=str(e)) from e
        su = sorted(_superusers())
        data["default_owner"] = su[0] if su else ""
        data["superusers"] = su
        return JSONResponse(data)

    @app.post(f"{PREFIX}/api/cron/preview", dependencies=[Depends(_auth)])
    async def _cron_preview(request: Request) -> JSONResponse:
        raw = await _read_json(request)
        # M4（REVIEW-e079b8d..3a3ce4a）：toggle/delete 与 save 同走两段确认——
        # AGENTS「定时页写操作两段确认」声称此前只覆盖 save，启停/删除绕过
        # 页面即可直达。preview 按 action 分流：save 用完整表单 normalize；
        # toggle/delete 只绑「操作对象 + 目标值」，防确认框与实际写入不一致。
        action = str(raw.get("action") or "save")
        if action in ("toggle", "delete", "run"):
            kind = str(raw.get("kind") or "agent_turn")
            jid = str(raw.get("id") or "")
            enabled = bool(raw.get("enabled"))
            if action in ("toggle", "run") and kind != "agent_turn":
                raise HTTPException(
                    status_code=400, detail="reminder_toggle_unsupported"
                )
            if not jid:
                raise HTTPException(status_code=422, detail="missing_id")
            bound = json.dumps(
                {"action": action, "kind": kind, "id": jid, "enabled": enabled},
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
            nonce = secrets.token_hex(8)
            return JSONResponse(
                {
                    "need_confirm": True,
                    "confirm_token": _confirm_token(nonce, f"cron_{action}", bound),
                    "confirm_nonce": nonce,
                    "expires_in": _WRITE_WINDOW,
                    "preview": {
                        "name": jid,
                        "kind": kind,
                        "cron": "",
                        "next_run_text": "",
                        "target": "",
                        "trusted": False,
                        "enabled": enabled,
                        "summary": ("启用" if enabled else "停用")
                        if action == "toggle"
                        else ("试跑（真实执行）" if action == "run" else "删除"),
                        "delete_after_run": False,
                    },
                }
            )
        try:
            item = cron_web.normalize_payload(raw, _superusers())
        except cron_web.CronWebError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        nonce = secrets.token_hex(8)
        return JSONResponse(
            {
                "need_confirm": True,
                "confirm_token": _confirm_token(nonce, "cron_save", _bound(item)),
                "confirm_nonce": nonce,
                "expires_in": _WRITE_WINDOW,
                "preview": {
                    "name": item["name"],
                    "kind": item["kind"],
                    "cron": item["cron"],
                    "next_run_text": item["next_run_text"],
                    "target": item["target"],
                    "trusted": item["trusted"],
                    "enabled": item["enabled"],
                    "summary": cron_web.describe(item),
                    "delete_after_run": item["delete_after_run"],
                },
            }
        )

    @app.post(f"{PREFIX}/api/cron/save", dependencies=[Depends(_auth)])
    async def _cron_save(request: Request) -> JSONResponse:
        raw = await _read_json(request)
        payload = raw.get("payload")
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="missing_payload")
        try:
            item = cron_web.normalize_payload(payload, _superusers())
        except cron_web.CronWebError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        err = _consume_confirm(
            str(raw.get("confirm_nonce") or ""),
            str(raw.get("confirm_token") or ""),
            "cron_save",
            _bound(item),
        )
        if err:
            raise HTTPException(status_code=400, detail=err)
        from agentcore.diagnostics import record as _record

        try:
            if item["kind"] == "reminder":
                if _store() is None:
                    # L2：与 delete 端点同口径的 None 预检（修前 AttributeError → 500）
                    raise cron_web.CronWebError("提醒存储不可用")
                target = await cron_web.save_reminder(item, _store())
            else:
                target = cron_web.save_agent_turn(item)
        except cron_web.CronWebError as e:
            _record(
                "cron_web_save_failed",
                job_kind=item["kind"],
                id=item.get("id") or "",
                reason=str(e),
            )
            raise HTTPException(status_code=409, detail=str(e)) from e
        except Exception as e:
            # add 成功、cancel 失败等路径可能已有部分写入：必须留服务端日志
            # 与失败审计，不能只把异常文本回给浏览器。
            logger.exception("cron save failed")
            _record(
                "cron_web_save_failed",
                job_kind=item["kind"],
                id=item.get("id") or "",
                reason=type(e).__name__,
            )
            raise HTTPException(
                status_code=409, detail=f"{type(e).__name__}: {e}"
            ) from e
        _record(
            "cron_web_saved",
            job_kind=item["kind"],
            id=target,
            trusted=item["trusted"],
            enabled=item["enabled"],
        )
        return JSONResponse({"ok": True, "id": target, "kind": item["kind"]})

    @app.post(f"{PREFIX}/api/cron/toggle", dependencies=[Depends(_auth)])
    async def _cron_toggle(request: Request) -> JSONResponse:
        raw = await _read_json(request)
        kind = str(raw.get("kind") or "agent_turn")
        jid = str(raw.get("id") or "")
        enabled = bool(raw.get("enabled"))
        if kind != "agent_turn":
            raise HTTPException(status_code=400, detail="reminder_toggle_unsupported")
        err = _consume_confirm(
            str(raw.get("confirm_nonce") or ""),
            str(raw.get("confirm_token") or ""),
            "cron_toggle",
            json.dumps(
                {"action": "toggle", "kind": kind, "id": jid, "enabled": enabled},
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ),
        )
        if err:
            raise HTTPException(status_code=400, detail=err)
        try:
            cron_web.toggle_agent_turn(jid, enabled)
        except cron_web.CronWebError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        from agentcore.diagnostics import record as _record

        _record("cron_web_toggled", id=jid, enabled=enabled)
        return JSONResponse({"ok": True, "enabled": enabled})

    @app.post(f"{PREFIX}/api/cron/delete", dependencies=[Depends(_auth)])
    async def _cron_delete(request: Request) -> JSONResponse:
        raw = await _read_json(request)
        kind = str(raw.get("kind") or "agent_turn")
        jid = str(raw.get("id") or "")
        err = _consume_confirm(
            str(raw.get("confirm_nonce") or ""),
            str(raw.get("confirm_token") or ""),
            "cron_delete",
            json.dumps(
                {"action": "delete", "kind": kind, "id": jid, "enabled": False},
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ),
        )
        if err:
            raise HTTPException(status_code=400, detail=err)
        try:
            if kind == "reminder":
                store = _store()
                if store is None:
                    raise cron_web.CronWebError("提醒存储不可用")
                ok = await store.schedule_cancel(jid, user_id=None)
                if not ok:
                    raise cron_web.CronWebError("提醒不存在（可能已被删除）")
            else:
                cron_web.delete_agent_turn(jid)
        except cron_web.CronWebError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        from agentcore.diagnostics import record as _record

        _record("cron_web_deleted", job_kind=kind, id=jid)
        return JSONResponse({"ok": True})

    @app.post(f"{PREFIX}/api/cron/run", dependencies=[Depends(_auth)])
    async def _cron_run(request: Request) -> JSONResponse:
        raw = await _read_json(request)
        jid = str(raw.get("id") or "")
        err = _consume_confirm(
            str(raw.get("confirm_nonce") or ""),
            str(raw.get("confirm_token") or ""),
            "cron_run",
            json.dumps(
                {"action": "run", "kind": "agent_turn", "id": jid, "enabled": False},
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ),
        )
        if err:
            raise HTTPException(status_code=400, detail=err)
        try:
            msg = cron_web.run_agent_turn(jid)
        except cron_web.CronWebError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        from agentcore.diagnostics import record as _record

        _record("cron_web_run", id=jid)
        return JSONResponse({"ok": True, "message": msg})


def _mount_settings_write_routes(app, _auth) -> None:
    """设置写面：预览 / 写入（两段确认 + TOTP + 审计）。"""

    @app.post(f"{PREFIX}/api/settings/preview", dependencies=[Depends(_auth)])
    async def _settings_preview(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception as e:
            raise HTTPException(status_code=422, detail="invalid json") from e
        key = str(payload.get("key") or "")
        try:
            scope, spec, _normalized, file_text = _validate_write(
                key, payload.get("value")
            )
        except cw.ValueValidationError as e:
            code = (
                409
                if str(e).startswith("cluster_disabled:")
                or str(e) == "legacy_model_key"
                else 422
            )
            raise HTTPException(status_code=code, detail=str(e)) from e
        if scope == "yaml":
            import yaml

            from .config_yaml import config_path

            try:
                data = yaml.safe_load(config_path().read_text(encoding="utf-8")) or {}
                cur = data
                for part in spec.path.split("."):
                    cur = cur[part]
            except Exception:
                cur = None
            old_file = cur
            current_runtime = None
        else:
            old_file = _env_value_or_none(key)
            if getattr(spec, "secret", False):
                # 凭据/URL 类只回 is_set，永不回值（REVIEW-1b16fa7..9c2d3c1
                # H2：preview 曾是零 2FA 的凭据外带通道）
                old_file = old_file is not None
            current_runtime = (
                old_file if getattr(spec, "secret", False) else os.getenv(key)
            )
        return JSONResponse(
            {
                "key": key,
                "scope": scope,
                "description": spec.description,
                "kind": spec.kind,
                "current_file": old_file,
                "current_runtime": current_runtime,
                "new_value": cw.masked(
                    file_text, secret=getattr(spec, "secret", False)
                ),
                "effective": "live" if spec.live else "boot",
            }
        )

    @app.post(f"{PREFIX}/api/settings/write", dependencies=[Depends(_auth)])
    async def _settings_write(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception as e:
            raise HTTPException(status_code=422, detail="invalid json") from e
        key = str(payload.get("key") or "")
        # P5 第一道：发确认码之前就挡掉过期版本——管理员不必白跑一趟私聊
        # 取 2FA 码才发现值已被别人改掉。真正的无竞态校验在写锁内（下面）。
        if _stale_revision(key, str(payload.get("base_rev") or "")):
            raise HTTPException(status_code=409, detail="stale_revision")
        try:
            scope, spec, normalized, file_text = _validate_write(
                key, payload.get("value")
            )
        except cw.ValueValidationError as e:
            reason = str(e)
            if reason in {"key_not_writable", "yaml_key_not_writable"}:
                raise HTTPException(status_code=403, detail=reason) from e
            if reason.startswith("cluster_disabled:") or reason == "legacy_model_key":
                # 簇开关关闭 / legacy 模型键：与"文件/键冲突"同档 409
                raise HTTPException(status_code=409, detail=reason) from e
            raise HTTPException(status_code=422, detail=reason) from e

        token = str(payload.get("confirm_token") or "")
        nonce = str(payload.get("confirm_nonce") or "")
        if not token or not nonce:
            # 第一段：校验通过，发确认码（绑定 nonce+key+新值+5 分钟窗口）
            nonce = secrets.token_hex(8)
            cur_old = _env_value_or_none(key)  # None = 文件缺失，前端显示"未设置"
            return JSONResponse(
                {
                    "need_confirm": True,
                    "confirm_token": _confirm_token(nonce, key, file_text),
                    "confirm_nonce": nonce,
                    "expires_in": _WRITE_WINDOW,
                    "key": key,
                    "scope": scope,
                    # 前端在确认框里就要说清"保存后立即生效/需重启"
                    "effective": ("live" if spec.live else "boot"),
                    "old": (
                        cw.masked(cur_old, secret=getattr(spec, "secret", False))
                        if cur_old is not None
                        else None
                    ),
                    "new": cw.masked(file_text, secret=getattr(spec, "secret", False)),
                }
            )
        err = _consume_confirm(nonce, token, key, file_text)
        if err:
            raise HTTPException(status_code=400, detail=err)
        if key == "LLM_MODEL":
            # 切模型前先探测：写坏一个模型名会让每轮对话都失败，而 web
            # 路径没有 /model reset 那样的即时自救入口。探测放在消耗确认码
            # **之后**（REVIEW-1b16fa7..9c2d3c1 H3：探测在前时
            # `model@http://attacker` 可让 bot 携主 LLM key POST 任意
            # URL——持 web token 即可触发、无需 2FA 的凭据外带通道；
            # 空 key 的 entry 经 _apply_entry 回落主 key）。探测失败时
            # 退还 nonce，管理员改个名字能直接重试（原"码还有效"的诉求
            # 以退还确认凭证实现）。
            from agentcore.llm.client import parse_model_spec

            # 裸模型名先对回池条目：否则会拿主端点/主 key 去探测
            # 另一家供应商的同名模型（与 /model 的池继承同口径）
            from agentcore.skills.registry import get_shared_llm_client

            from .model_switch import probe_failure_detail

            entry = get_shared_llm_client().resolve_entry(
                parse_model_spec(file_text, allow_key=False)
            )
            detail = await probe_failure_detail(entry)
            if detail:
                _used_confirms.pop(nonce, None)  # 退还本次确认：改名重试
                raise HTTPException(status_code=409, detail=detail)

        async with _write_lock:  # 单进程写者串行化
            # P5 乐观锁：**落盘前**再比对一次版本。放在锁内是因为两个管理员
            # 的二次确认可能相隔很久（2FA 取码要私聊往返），值在这期间被
            # 另一个人改掉时，先前的确认依旧有效——只有这里的比对能挡住
            # 「后写静默覆盖前写」。
            if _stale_revision(key, str(payload.get("base_rev") or "")):
                raise HTTPException(status_code=409, detail="stale_revision")
            try:
                # 备份/补丁/原子写/写后验证/失败还原集中在一处：
                # .env 与 config.yaml 走同一组不变量
                if scope == "yaml":
                    from . import config_yaml as cy

                    result = cy.write_yaml_key(spec, normalized, file_text)
                else:
                    result = cw.write_env_key(spec, file_text)
            except cw.ValueValidationError as e:
                # symlink fail-closed / 同键重复出现（合法请求撞脏文件）
                raise HTTPException(status_code=409, detail=str(e)) from e
            except ValueError as e:
                # config_yaml 的定位错误（key_not_found/重复行）
                raise HTTPException(status_code=409, detail=str(e)) from e
            except cw.EnvWriteError as e:
                raise HTTPException(status_code=500, detail=str(e)) from e
        old_value = result.old
        backup = result.backup
        if scope == "yaml":
            from . import config_yaml as cy

            effective = cy.apply_runtime(spec, normalized)
        else:
            effective = cw.apply_runtime(spec, normalized, file_text)
        from agentcore.diagnostics import record as _record

        _record(
            "config_write",
            key=key,
            old=cw.masked(old_value, secret=getattr(spec, "secret", False)),
            new=cw.masked(file_text, secret=getattr(spec, "secret", False)),
            backup=backup.name,
            effective=effective,
            # 定稿「审计 who/when/key/old→new」的 who：CIDR 是门禁不是
            # 记录，同一 token 多人共持时靠它区分操作者（REVIEW M10）
            source_ip=request.client.host if request.client else "",
            confirm_nonce=nonce,
        )
        return JSONResponse(
            {
                "ok": True,
                "key": key,
                "scope": scope,
                "old": cw.masked(old_value, secret=getattr(spec, "secret", False)),
                "new": cw.masked(file_text, secret=getattr(spec, "secret", False)),
                "effective": effective,
                "backup": backup.name,
                # P5：把新版本号回给前端，省一次全量刷新
                "rev": _settings_rev(key),
            }
        )


def _mount_llm_provider_routes(app, _auth) -> None:
    """LLM provider CRUD：保存 / 删除 / 设主 / 排序 / 测试连接。"""

    # ---- 多 LLM Provider：CRUD / 设主 / 排序 / 测试连接 ----
    # key 只写不回显：GET 的 provider 列表由 model_status().providers 提供，
    # 只含 key_set；本接口的确认码把最终 provider（含 key）绑进 HMAC。
    @app.post(
        f"{PREFIX}/api/settings/llm/providers",
        dependencies=[Depends(_auth)],
    )
    async def _llm_providers(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception as e:
            raise HTTPException(status_code=422, detail="invalid json") from e
        action = str(payload.get("action") or "save").strip().lower()
        from agentcore.llm import providers as ps
        from agentcore.skills.registry import get_shared_llm_client

        client = get_shared_llm_client()
        try:
            cfg = ps.load()
        except FileNotFoundError:
            from agentcore.llm.client import _CFG

            cfg = ps.migrate_from_env(_CFG)
        except Exception as e:
            raise HTTPException(
                status_code=500, detail=f"providers_load:{type(e).__name__}"
            ) from e

        if action == "test":
            pid = str(payload.get("id") or "")
            provider = cfg.by_id(pid)
            if provider is None:
                raise HTTPException(status_code=404, detail="provider_not_found")
            from .model_switch import provider_probe_detail

            detail = await provider_probe_detail(provider)
            # 测试连接会把 key 发到 provider 端点：留审计（不含 key）。
            # 它也是写面唯一不需要两段确认的动作，审计是事后追责的唯一线索。
            from agentcore.diagnostics import record as _record

            _record(
                "config_write",
                key="llm:test",
                new=provider.id,
                mode="llm-provider-test",
                source_ip=request.client.host if request.client else "",
            )
            return JSONResponse({"ok": not detail, "detail": detail})

        # ---- 先算出待确认的规范值（HMAC 绑定）----
        if action == "save":
            raw = payload.get("provider")
            if not isinstance(raw, dict):
                raise HTTPException(status_code=422, detail="provider_required")
            existing = cfg.by_id(str(raw.get("id") or "").strip().lower())
            merged = dict(raw)
            if existing is not None:
                merged["id"] = existing.id
                # H2：改端点/协议但 key 留空 = 把旧 key 发到新端点（凭据外带）。
                # 必须要求显式提供新 key（或 clear_key）才允许改这两个字段。
                new_endpoint = (
                    str(
                        merged.get("endpoint")
                        or merged.get("base_url")
                        or existing.base_url
                    )
                    .strip()
                    .rstrip("/")
                )
                new_protocol = (
                    str(merged.get("protocol") or existing.protocol).strip().lower()
                )
                key_provided = bool(str(raw.get("api_key") or "").strip()) or bool(
                    payload.get("clear_key")
                )
                if (
                    new_endpoint != existing.base_url
                    or new_protocol != existing.protocol
                ) and not key_provided:
                    raise HTTPException(
                        status_code=409,
                        detail="provider_key_required_for_endpoint_change",
                    )
                if payload.get("clear_key"):
                    merged["api_key"] = ""
                elif not str(raw.get("api_key") or "").strip():
                    merged["api_key"] = existing.api_key
            else:
                merged["api_key"] = str(raw.get("api_key") or "")
                if not str(merged.get("id") or "").strip():
                    used = {p.id for p in cfg.providers}
                    merged["id"] = ps._unique_id(
                        ps._slug(str(merged.get("name") or merged.get("model") or "")),
                        used,
                    )
            try:
                provider = ps.validate_provider(merged)
            except ps.ProviderConfigError as e:
                raise HTTPException(status_code=422, detail=str(e)) from e
            value_text = json.dumps(
                provider.__dict__, sort_keys=True, ensure_ascii=False
            )
            confirm_key = f"llm:save:{provider.id}"
            preview = {
                "id": provider.id,
                "name": provider.name,
                "protocol": provider.protocol,
                "model": provider.model,
                "key_set": bool(provider.api_key),
            }
        elif action == "delete":
            pid = str(payload.get("id") or "")
            if cfg.by_id(pid) is None:
                raise HTTPException(status_code=404, detail="provider_not_found")
            if len(cfg.providers) <= 1:
                raise HTTPException(status_code=409, detail="last_provider")
            value_text = f"delete:{pid}"
            confirm_key = "llm:delete"
            preview = {"id": pid}
        elif action in {"set_active", "reorder"}:
            value_text = (
                str(payload.get("id") or "")
                if action == "set_active"
                else ",".join(str(x) for x in payload.get("ids") or [])
            )
            confirm_key = f"llm:{action}"
            preview = {"action": action, "value": value_text}
        else:
            raise HTTPException(status_code=422, detail="unknown_action")

        token = str(payload.get("confirm_token") or "")
        nonce = str(payload.get("confirm_nonce") or "")
        if not token or not nonce:
            nonce = secrets.token_hex(8)
            return JSONResponse(
                {
                    "need_confirm": True,
                    "confirm_token": _confirm_token(nonce, confirm_key, value_text),
                    "confirm_nonce": nonce,
                    "expires_in": _WRITE_WINDOW,
                    "action": action,
                    "preview": preview,
                }
            )
        err = _consume_confirm(
            nonce,
            token,
            confirm_key,
            value_text,
        )
        if err:
            raise HTTPException(status_code=400, detail=err)

        # ---- 提交：先改副本，保存成功后才 reload 运行态 ----
        if action == "save":
            if existing is not None:
                cfg.providers = [
                    provider if p.id == provider.id else p for p in cfg.providers
                ]
            else:
                cfg.providers.append(provider)
                if cfg.by_id(cfg.active) is None:
                    cfg.active = provider.id
        elif action == "delete":
            cfg.providers = [p for p in cfg.providers if p.id != pid]
            if cfg.active == pid:
                cfg.active = next(
                    (p.id for p in cfg.providers if p.enabled),
                    cfg.providers[0].id,
                )
        elif action == "set_active":
            target = cfg.by_id(value_text)
            if target is None:
                raise HTTPException(status_code=404, detail="provider_not_found")
            if not target.enabled:
                raise HTTPException(status_code=409, detail="provider_disabled")
            cfg.active = target.id
        else:  # reorder
            ids = [x for x in value_text.split(",") if x]
            if sorted(ids) != sorted(p.id for p in cfg.providers):
                raise HTTPException(status_code=422, detail="reorder_not_permutation")
            by_id = {p.id: p for p in cfg.providers}
            cfg.providers = [by_id[i] for i in ids]

        try:
            ps.save(cfg)
        except ps.ProviderConfigError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        client.reload_providers()
        from agentcore.diagnostics import record as _record

        _record(
            "config_write",
            key=confirm_key,
            new=json.dumps(preview, ensure_ascii=False)[:200],
            mode="llm-provider",
            source_ip=request.client.host if request.client else "",
            confirm_nonce=nonce,
        )
        return JSONResponse(
            {
                "ok": True,
                "action": action,
                "active": cfg.active,
                "providers": [p.public() for p in cfg.providers],
            }
        )


def _mount_search_provider_routes(app, _auth) -> None:
    """搜索源 CRUD：保存 / 删除 / 排序 / 测试连接（按顺序 fallback）。"""

    # ---- 多搜索源：CRUD / 排序 / 测试连接（fallback 容错）----
    # key 只写不回显：GET 的源列表由 model_config.search.providers 提供
    # （admin_view，只含 key_set）；本接口的确认码把最终源（含 key）绑进 HMAC。
    # 无 set_active：搜索按列表顺序 fallback，顺序即优先级（reorder 调整）。
    @app.post(
        f"{PREFIX}/api/settings/search/providers",
        dependencies=[Depends(_auth)],
    )
    async def _search_providers(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception as e:
            raise HTTPException(status_code=422, detail="invalid json") from e
        action = str(payload.get("action") or "save").strip().lower()
        from agentcore.skills import search_providers as sp

        try:
            cfg = sp.load()
        except FileNotFoundError:
            cfg = sp.migrate_from_env()
        except Exception as e:
            raise HTTPException(
                status_code=500,
                detail=f"search_providers_load:{type(e).__name__}",
            ) from e

        if action == "test":
            pid = str(payload.get("id") or "")
            provider = cfg.by_id(pid)
            if provider is None:
                raise HTTPException(status_code=404, detail="provider_not_found")
            detail = await _search_probe_detail(provider)
            from agentcore.diagnostics import record as _record

            _record(
                "config_write",
                key="search:test",
                new=provider.id,
                mode="search-provider-test",
                source_ip=request.client.host if request.client else "",
            )
            return JSONResponse({"ok": not detail, "detail": detail})

        # ---- 先算出待确认的规范值（HMAC 绑定）----
        if action == "save":
            raw = payload.get("provider")
            if not isinstance(raw, dict):
                raise HTTPException(status_code=422, detail="provider_required")
            existing = cfg.by_id(str(raw.get("id") or "").strip().lower())
            merged = dict(raw)
            if existing is not None:
                merged["id"] = existing.id
                # H2：改端点/格式但 key 留空 = 把旧 key 发到新端点（凭据外带）。
                new_endpoint = (
                    str(
                        merged.get("endpoint")
                        or merged.get("base_url")
                        or existing.base_url
                    )
                    .strip()
                    .rstrip("/")
                )
                new_format = (
                    str(merged.get("format") or existing.format).strip().lower()
                )
                key_provided = bool(str(raw.get("api_key") or "").strip()) or bool(
                    payload.get("clear_key")
                )
                if (
                    new_endpoint != existing.base_url or new_format != existing.format
                ) and not key_provided:
                    raise HTTPException(
                        status_code=409,
                        detail="provider_key_required_for_endpoint_change",
                    )
                if payload.get("clear_key"):
                    merged["api_key"] = ""
                elif not str(raw.get("api_key") or "").strip():
                    merged["api_key"] = existing.api_key
            else:
                merged["api_key"] = str(raw.get("api_key") or "")
                if not str(merged.get("id") or "").strip():
                    used = {p.id for p in cfg.providers}
                    merged["id"] = sp._unique_id(
                        sp._slug(str(merged.get("name") or "")),
                        used,
                    )
            try:
                provider = sp.validate_provider(merged)
            except sp.SearchProviderConfigError as e:
                raise HTTPException(status_code=422, detail=str(e)) from e
            value_text = json.dumps(
                provider.__dict__, sort_keys=True, ensure_ascii=False
            )
            confirm_key = f"search:save:{provider.id}"
            preview = {
                "id": provider.id,
                "name": provider.name,
                "format": provider.format,
                "key_set": bool(provider.api_key),
            }
        elif action == "delete":
            pid = str(payload.get("id") or "")
            if cfg.by_id(pid) is None:
                raise HTTPException(status_code=404, detail="provider_not_found")
            if len(cfg.providers) <= 1:
                raise HTTPException(status_code=409, detail="last_provider")
            value_text = f"delete:{pid}"
            confirm_key = "search:delete"
            preview = {"id": pid}
        elif action == "reorder":
            value_text = ",".join(str(x) for x in payload.get("ids") or [])
            confirm_key = "search:reorder"
            preview = {"action": action, "value": value_text}
        else:
            raise HTTPException(status_code=422, detail="unknown_action")

        token = str(payload.get("confirm_token") or "")
        nonce = str(payload.get("confirm_nonce") or "")
        if not token or not nonce:
            nonce = secrets.token_hex(8)
            return JSONResponse(
                {
                    "need_confirm": True,
                    "confirm_token": _confirm_token(nonce, confirm_key, value_text),
                    "confirm_nonce": nonce,
                    "expires_in": _WRITE_WINDOW,
                    "action": action,
                    "preview": preview,
                }
            )
        err = _consume_confirm(
            nonce,
            token,
            confirm_key,
            value_text,
        )
        if err:
            raise HTTPException(status_code=400, detail=err)

        # ---- 提交：先改副本，保存成功后才 reload 运行态 ----
        if action == "save":
            if existing is not None:
                cfg.providers = [
                    provider if p.id == provider.id else p for p in cfg.providers
                ]
            else:
                cfg.providers.append(provider)
        elif action == "delete":
            cfg.providers = [p for p in cfg.providers if p.id != pid]
        else:  # reorder
            ids = [x for x in value_text.split(",") if x]
            if sorted(ids) != sorted(p.id for p in cfg.providers):
                raise HTTPException(status_code=422, detail="reorder_not_permutation")
            by_id = {p.id: p for p in cfg.providers}
            cfg.providers = [by_id[i] for i in ids]

        try:
            sp.save(cfg)
        except sp.SearchProviderConfigError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        from agentcore.diagnostics import record as _record

        _record(
            "config_write",
            key=confirm_key,
            new=json.dumps(preview, ensure_ascii=False)[:200],
            mode="search-provider",
            source_ip=request.client.host if request.client else "",
            confirm_nonce=nonce,
        )
        return JSONResponse(
            {
                "ok": True,
                "action": action,
                "providers": [p.public() for p in cfg.providers],
            }
        )


def _mount_nudge_write_routes(app, _auth) -> None:
    """主动联系写面：配置保存 / 立即试发。"""

    # ---- 主动联系（nudge）：只读状态 + 全量配置编辑 ----
    # 与人格/provider 同一套写面纪律：两段确认（HMAC 绑定将要写入的
    # 配置文本）+ 2FA + 审计 + 改前备份。配置里只有目标 QQ 与参数，
    # 没有任何凭据；目标 QQ 属于管理员自己的标识，与 provider 面板的
    # endpoint 同口径（web 面本身已 token + CIDR 门禁）。
    @app.post(f"{PREFIX}/api/nudge/save", dependencies=[Depends(_auth)])
    async def _nudge_save(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception as e:
            raise HTTPException(status_code=422, detail="invalid json") from e
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="not_an_object")
        raw = payload.get("config")
        if not isinstance(raw, dict):
            raise HTTPException(status_code=422, detail="config_not_an_object")
        from agentcore.scheduler import nudge as nudge_mod

        # 配置路径不依赖服务实例：targets 还是空时服务根本没注册，
        # 而"写下第一个目标"恰恰是启用它的前提
        path = Path(
            (os.getenv("AGENT_NUDGE_CONFIG") or "").strip()
            or nudge_mod.DEFAULT_CONFIG_FILE
        )
        # 前端只提交 UI 渲染的字段：缺的键必须沿用当前配置，不能掉回
        # 内置默认（否则改一次 max_chars 就把 max_failures /
        # retry_delay_seconds 这类没上 UI 的参数静默重置）
        try:
            seed = _boot_config()
        except Exception:
            seed = None
        current = _nudge_config_payload(nudge_mod.load_nudge_config(path, config=seed))
        # 复用配置收敛：非法值在这里就被钳制/告警，不会写坏文件
        merged = {**current, **raw}
        cfg = nudge_mod._coerce(merged)
        if not cfg.targets:
            raise HTTPException(
                status_code=422,
                detail="targets_empty（至少配一个 private:<QQ号>）",
            )
        confirm_key = "nudge:save"
        # 确认码绑定"将要写入的配置文本"（含沿用自当前配置的键）：
        # 拿到码也改不了别的内容，别人在此期间改了文件也会让码失效
        file_text = json.dumps(merged, ensure_ascii=False, sort_keys=True)
        preview = {
            "enabled": cfg.enabled,
            "targets": cfg.targets,
            "quiet": f"{cfg.quiet_start}-{cfg.quiet_end}",
            "hot_topics": cfg.hot_topics,
            "memory_events": cfg.memory_events,
            "max_chars": cfg.max_chars,
        }
        token = str(payload.get("confirm_token") or "")
        nonce = str(payload.get("confirm_nonce") or "")
        if not token or not nonce:
            nonce = secrets.token_hex(8)
            return JSONResponse(
                {
                    "need_confirm": True,
                    "confirm_token": _confirm_token(nonce, confirm_key, file_text),
                    "confirm_nonce": nonce,
                    "expires_in": _WRITE_WINDOW,
                    "action": "save",
                    "preview": preview,
                }
            )
        err = _consume_confirm(nonce, token, confirm_key, file_text)
        if err:
            raise HTTPException(status_code=400, detail=err)
        async with _write_lock:
            backup = None
            try:
                if path.exists():
                    bdir = Path(os.getenv("AGENT_WEB_BACKUP_DIR", "data/backups"))
                    bdir.mkdir(parents=True, exist_ok=True)
                    stamp = time.strftime("%Y%m%d-%H%M%S")
                    backup = bdir / f"nudge-{stamp}.json"
                    _atomic_copy_0600(path, backup)
                    olds = sorted(
                        bdir.glob("nudge-*.json"),
                        key=lambda p: p.stat().st_mtime,
                        reverse=True,
                    )[10:]
                    for old in olds:
                        old.unlink(missing_ok=True)
                ok = nudge_mod.save_nudge_config(path, cfg)
            except OSError as e:
                raise HTTPException(status_code=500, detail=f"write_failed: {e}") from e
        if not ok:
            raise HTTPException(status_code=500, detail="write_failed")
        svc = _nudge_service()
        if svc is not None:
            svc.reload_config()
        from agentcore.diagnostics import record as _record

        _record(
            "config_write",
            key=confirm_key,
            new=json.dumps(preview, ensure_ascii=False)[:200],
            mode="nudge",
            source_ip=request.client.host if request.client else "",
            confirm_nonce=nonce,
        )
        return JSONResponse({"ok": True, "backup": backup.name if backup else None})

    @app.post(f"{PREFIX}/api/nudge/run", dependencies=[Depends(_auth)])
    async def _nudge_run(request: Request) -> JSONResponse:
        """立即试发一条：会真的往你私聊发消息，因此仍走两段确认。"""
        try:
            payload = await request.json()
        except Exception as e:
            raise HTTPException(status_code=422, detail="invalid json") from e
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="not_an_object")
        kind = str(payload.get("kind") or "normal")
        if kind not in ("normal", "goodbye"):
            raise HTTPException(status_code=422, detail="bad_kind")
        confirm_key = f"nudge:run:{kind}"
        file_text = kind
        token = str(payload.get("confirm_token") or "")
        nonce = str(payload.get("confirm_nonce") or "")
        if not token or not nonce:
            nonce = secrets.token_hex(8)
            return JSONResponse(
                {
                    "need_confirm": True,
                    "confirm_token": _confirm_token(nonce, confirm_key, file_text),
                    "confirm_nonce": nonce,
                    "expires_in": _WRITE_WINDOW,
                    "action": "run",
                    "preview": {"kind": kind},
                }
            )
        err = _consume_confirm(nonce, token, confirm_key, file_text)
        if err:
            raise HTTPException(status_code=400, detail=err)
        svc = _nudge_service()
        if svc is None:
            raise HTTPException(status_code=409, detail="nudge_not_initialized")
        result = await svc.run_now(kind)
        from agentcore.diagnostics import record as _record

        _record(
            "nudge_run",
            kind=kind,
            source_ip=request.client.host if request.client else "",
            confirm_nonce=nonce,
        )
        return JSONResponse({"ok": True, "result": result})


def _mount_persona_write_routes(app, _auth) -> None:
    """人格写面：保存 / 删除 / 群人格绑定。"""

    # ---- 人格导入/编辑/删除：两段确认（HMAC 绑定最终 md 文本）----
    # 确认码绑定的 file_text 由 manager.render_persona_md 生成——与
    # save 共用同一渲染函数，拿到码也改不了别的名字/别的正文。
    @app.post(f"{PREFIX}/api/personas/save", dependencies=[Depends(_auth)])
    async def _persona_save(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception as e:
            raise HTTPException(status_code=422, detail="invalid json") from e
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="not_an_object")
        pm = _persona_manager()
        if pm is None:
            raise HTTPException(
                status_code=409, detail="persona_manager_not_initialized"
            )
        name = str(payload.get("name") or "").strip()
        description = str(payload.get("description") or "")
        body = str(payload.get("body") or "")
        default = bool(payload.get("default"))
        # 预校验（与确认码解耦：坏输入直接 422，不浪费一次挑战窗口）
        try:
            from agentcore.personas.manager import render_persona_md

            file_text = render_persona_md(name, description, body, default)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        existing = pm.get(name)
        confirm_key = f"persona:save:{name}"
        preview = {
            "name": name,
            "description": description[:80],
            "default": default,
            "body_len": len(body),
            "overwrite": existing is not None,
        }
        token = str(payload.get("confirm_token") or "")
        nonce = str(payload.get("confirm_nonce") or "")
        if not token or not nonce:
            nonce = secrets.token_hex(8)
            return JSONResponse(
                {
                    "need_confirm": True,
                    "confirm_token": _confirm_token(nonce, confirm_key, file_text),
                    "confirm_nonce": nonce,
                    "expires_in": _WRITE_WINDOW,
                    "action": "save",
                    "preview": preview,
                }
            )
        err = _consume_confirm(nonce, token, confirm_key, file_text)
        if err:
            raise HTTPException(status_code=400, detail=err)
        backup = None
        async with _write_lock:  # 单进程写者串行化（备份 + 落盘一体）
            try:
                if existing is not None:
                    # 改前备份：覆盖是唯一会丢旧内容的动作（写面纪律）。
                    # 落点是 web 备份根（AGENT_WEB_BACKUP_DIR，测试注入
                    # tmp）下的 personas/ 子目录——不能用 backup_dir()
                    # 的 .parent：env 覆盖时父目录会撞上 PERSONAS_DIR
                    # （e2e 实测抓到：.bak 落进了人格目录本身）
                    bdir = (
                        Path(os.getenv("AGENT_WEB_BACKUP_DIR", "data/backups"))
                        / "personas"
                    )
                    bdir.mkdir(parents=True, exist_ok=True)
                    # 上轮遗留 M1 三重不一致一并修：① write_bytes 落
                    # 0644（人格正文非凭据但同样不该全局可读）→ O_NOFOLLOW
                    # 0600 一步到位；② 秒级同名，同秒两次保存后者覆前者
                    # → 唯一名（时间戳 + 单调计数）；③ 无滚动 → 每人格
                    # 保留最近 _PERSONA_BAK_KEEP 份。
                    backup = _persona_backup_path(bdir, name)
                    _atomic_copy_0600(Path(existing.file), backup)
                    _prune_persona_backups(bdir, name)
                pm.save(name, description, body, default)
            except ValueError as e:
                raise HTTPException(status_code=422, detail=str(e)) from e
            except OSError as e:
                raise HTTPException(status_code=500, detail=str(e)) from e
        from agentcore.diagnostics import record as _record

        _record(
            "config_write",
            key=confirm_key,
            new=json.dumps(preview, ensure_ascii=False)[:200],
            mode="persona-save",
            source_ip=request.client.host if request.client else "",
            confirm_nonce=nonce,
            backup=backup.name if backup else None,
        )
        return JSONResponse(
            {
                "ok": True,
                "action": "save",
                "name": name,
                "backup": backup.name if backup else None,
            }
        )

    @app.post(f"{PREFIX}/api/personas/delete", dependencies=[Depends(_auth)])
    async def _persona_delete(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception as e:
            raise HTTPException(status_code=422, detail="invalid json") from e
        pm = _persona_manager()
        if pm is None:
            raise HTTPException(
                status_code=409, detail="persona_manager_not_initialized"
            )
        name = str(payload.get("name") or "").strip()
        if not name:
            raise HTTPException(status_code=422, detail="name_required")
        target = pm.get(name)
        if target is None:
            raise HTTPException(status_code=404, detail="persona_not_found")
        # 删默认人格会让「未选人格的用户」失去兜底：拒删，先把别的
        # persona 设为 default 再删（或走 SSH）。**判定必须与
        # PersonaManager.default() 同源**——PERSONAS_DEFAULT 指定的默认人格
        # 其 md 标志可能不是 default，只查 target.default 会漏判（删掉后
        # 未选人格的用户静默失去兜底；f76cadf 同款问题在 main 实锤）
        current_default = pm.default()
        if current_default is not None and current_default.name == target.name:
            raise HTTPException(status_code=409, detail="persona_default")
        confirm_key = f"persona:delete:{name}"
        preview = {"name": name}
        token = str(payload.get("confirm_token") or "")
        nonce = str(payload.get("confirm_nonce") or "")
        if not token or not nonce:
            nonce = secrets.token_hex(8)
            return JSONResponse(
                {
                    "need_confirm": True,
                    "confirm_token": _confirm_token(nonce, confirm_key, name),
                    "confirm_nonce": nonce,
                    "expires_in": _WRITE_WINDOW,
                    "action": "delete",
                    "preview": preview,
                }
            )
        err = _consume_confirm(nonce, token, confirm_key, name)
        if err:
            raise HTTPException(status_code=400, detail=err)
        async with _write_lock:
            try:
                ok = pm.delete(name)
            except ValueError as e:
                raise HTTPException(status_code=422, detail=str(e)) from e
            except OSError as e:
                raise HTTPException(status_code=500, detail=str(e)) from e
        if not ok:
            raise HTTPException(status_code=404, detail="persona_not_found")
        from agentcore.diagnostics import record as _record

        _record(
            "config_write",
            key=confirm_key,
            new=name,
            mode="persona-delete",
            source_ip=request.client.host if request.client else "",
            confirm_nonce=nonce,
        )
        return JSONResponse({"ok": True, "action": "delete", "name": name})

    @app.post(f"{PREFIX}/api/personas/group", dependencies=[Depends(_auth)])
    async def _persona_group(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception as e:
            raise HTTPException(status_code=422, detail="invalid json") from e
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="not_an_object")
        pm = _persona_manager()
        mem = _memory_store()
        if pm is None or mem is None:
            raise HTTPException(
                status_code=409, detail="persona_system_not_initialized"
            )
        action = str(payload.get("action") or "save").strip().lower()
        group_id = str(payload.get("group_id") or "").strip()
        # 群号必须是 ASCII 数字：全角数字 isdigit() 也会 True（历史坑）
        if not (group_id.isascii() and group_id.isdigit()):
            raise HTTPException(status_code=422, detail="invalid_group_id")
        if action == "save":
            persona_name = str(payload.get("persona") or "").strip()
            persona = pm.get(persona_name) if persona_name else None
            if persona is None:
                raise HTTPException(status_code=422, detail="persona_not_found")
            confirm_key = f"persona:group:{group_id}"
            value_text = f"{group_id}:{persona.name}"
            preview = {"group_id": group_id, "persona": persona.name}
        elif action == "delete":
            confirm_key = f"persona:group:{group_id}"
            value_text = f"delete:{group_id}"
            preview = {"group_id": group_id}
        else:
            raise HTTPException(status_code=422, detail="unknown_action")

        token = str(payload.get("confirm_token") or "")
        nonce = str(payload.get("confirm_nonce") or "")
        if not token or not nonce:
            nonce = secrets.token_hex(8)
            return JSONResponse(
                {
                    "need_confirm": True,
                    "confirm_token": _confirm_token(nonce, confirm_key, value_text),
                    "confirm_nonce": nonce,
                    "expires_in": _WRITE_WINDOW,
                    "action": action,
                    "preview": preview,
                }
            )
        err = _consume_confirm(
            nonce,
            token,
            confirm_key,
            value_text,
        )
        if err:
            raise HTTPException(status_code=400, detail=err)
        async with _write_lock:
            if action == "save":
                await mem.set_group_persona(group_id, preview["persona"])
            else:
                existed = await mem.clear_group_persona(group_id)
                if not existed:
                    raise HTTPException(
                        status_code=404, detail="group_persona_not_found"
                    )
        from agentcore.diagnostics import record as _record

        _record(
            "config_write",
            key=confirm_key,
            new=json.dumps(preview, ensure_ascii=False)[:200],
            mode="persona-group",
            source_ip=request.client.host if request.client else "",
            confirm_nonce=nonce,
        )
        return JSONResponse({"ok": True, "action": action, **preview})


def _mount_reboot_routes(app, _auth) -> None:
    """重启面：与写面同门禁 + 两段确认。"""

    # ---- 重启面：与写面同门禁 + 两段确认（QQ /reboot 是 superuser 直执行）----
    @app.post(f"{PREFIX}/api/reboot", dependencies=[Depends(_auth)])
    async def _reboot(request: Request) -> JSONResponse:
        try:
            payload = await request.json()
        except Exception as e:
            raise HTTPException(status_code=422, detail="invalid json") from e
        if not isinstance(payload, dict):
            raise HTTPException(status_code=422, detail="not_an_object")
        from plugins.qq_agent_adapter import reboot as rb

        # M4（2026-11 评审）：更新窗口内的并发重启会触发 self_update 误回滚
        # （execve 同 PID → boot_ready 永不上当 → 90s 后 reset --hard）。
        # 放在两段确认**之前**：别为一次注定被拒的重启烧掉 confirm nonce。
        blocked = rb.update_block_reason()
        if blocked:
            raise HTTPException(status_code=409, detail=blocked)
        strategy, argv = rb.reboot_plan()
        reason = str(payload.get("reason") or "")
        token = str(payload.get("confirm_token") or "")
        nonce = str(payload.get("confirm_nonce") or "")
        if not token or not nonce:
            nonce = secrets.token_hex(8)
            return JSONResponse(
                {
                    "need_confirm": True,
                    "confirm_token": _confirm_token(nonce, "__reboot__", reason),
                    "confirm_nonce": nonce,
                    "strategy": strategy,
                    # 与审计同口径只回 argv[:1]：运维可能把连接串/凭据
                    # 写进 AGENT_REBOOT_CMD 参数（REVIEW L8）
                    "cmd": argv[:1] if argv else [],
                    "expires_in": _WRITE_WINDOW,
                }
            )
        err = _consume_confirm(nonce, token, "__reboot__", reason)
        if err:
            raise HTTPException(status_code=400, detail=err)
        from agentcore.diagnostics import record as _record

        _record(
            "reboot_requested",
            by=f"web:{request.client.host if request.client else ''}",
            strategy=strategy,
            cmd=(argv or [])[:1],
            reason=reason[:80],
        )
        rb.schedule_reboot()
        return JSONResponse(
            {
                "ok": True,
                "strategy": strategy,
                "restart_in_seconds": int(rb.reboot_delay()) + 1,
            }
        )


def mount_web(app=None) -> bool:
    """把只读总览挂到 ASGI 应用上；返回是否挂载。

    ``app`` 为 None 时取 NoneBot 的 app（生产路径）。测试可传独立 FastAPI
    实例，避免污染全局 NoneBot 应用。未配 token / 取不到 app 都不挂载。
    """
    token = _web_token()
    if not token:
        logger.info("web 总览未挂载：AGENT_WEB_TOKEN 未配置（fail-closed）")
        return False
    if not token.isascii():
        # compare_digest 对非 ASCII str 抛 TypeError（会变 500 而非 401），
        # 整个 web 面不可用——挂载期直接拒绝并给出可行动的告警
        logger.error(
            "web 总览未挂载：AGENT_WEB_TOKEN 含非 ASCII 字符，请改用纯 ASCII token"
        )
        return False
    if Request is None or FastAPI is None:
        logger.info("web 总览未挂载：当前环境没有 fastapi")
        return False
    try:
        if app is None:
            from nonebot import get_app

            app = get_app()
        if not isinstance(app, FastAPI):
            logger.warning("web 总览未挂载：当前 driver 的 app 不是 FastAPI 实例")
            return False

        async def _auth(request: Request) -> None:
            if not _ip_allowed(request.client.host if request.client else ""):
                raise HTTPException(status_code=403, detail="source ip not allowed")
            header = request.headers.get("authorization") or ""
            supplied = header[7:].strip() if header[:7].lower() == "bearer " else ""
            # 数据面只认登录签发的会话凭证：会话只能由 token(+2FA) 经
            # /api/login 换得。原始 web token 在这里**必须**失效，否则
            # 持 token 者绕过 2FA 直连写面，登录门形同虚设。
            if not supplied or not _session_valid(supplied):
                raise HTTPException(status_code=401, detail="invalid session")

        _mount_core_routes(app, _auth)
        if _write_enabled():
            _mount_backup_write_routes(app, _auth)
            _mount_cron_write_routes(app, _auth)
            _mount_settings_write_routes(app, _auth)
            _mount_llm_provider_routes(app, _auth)
            _mount_search_provider_routes(app, _auth)
            _mount_nudge_write_routes(app, _auth)
            _mount_persona_write_routes(app, _auth)
            _mount_reboot_routes(app, _auth)

        logger.info("web 总览已挂载：%s/（token 已配置）", PREFIX)
        return True
    except Exception:
        logger.exception("web 总览挂载失败（不影响 bot 运行）")
        return False
