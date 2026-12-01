"""仓库级不变量守卫：把 AGENTS.md §4 的高复发铁律变成 CI 可执行断言。

来源：2026-10-11「通用规范评审」的落地项。三条铁律此前只靠文档约定 + 事后评审发现，
同型问题跨轮复发（ssh_run 输出不围栏 → 下一轮 run_shell/log_tail 同类 H；
`.env.example` 缺 env 以 M8/M9 多次复发），本文件把它们前置到测试层。

组织方式（防恒真断言）：每条守卫 = 探测器单测（``tmp_path`` 投毒，**必须检出**）
+ 真实仓库断言（当前应为零命中）。只写后者的话，把探测器改坏也不会红。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
AGENTCORE = REPO_ROOT / "agentcore"
PLUGINS = REPO_ROOT / "plugins"

# AGENTS.md §1 唯一既存豁免：agentcore/skills/file_sender.py 对 nonebot 的
# 受保护可选导入（try/except + 降级 None，REVIEW-679c9b3..c472e56 L11）。
LAYERING_EXEMPTIONS = {"agentcore/skills/file_sender.py"}

# BACKLOG §6 已入档的已知死代码：LLMClient.embeddings 无生产调用方，
# LLM_EMBEDDING_MODEL 有意不补文档（记录结论，不补文档）。
ENV_DOC_EXEMPTIONS = {
    "LLM_EMBEDDING_MODEL",
    # /update 的准入标记：由生产 systemd unit 以 Environment= 注入，**刻意不写进
    # .env**——写进去就等于给了一个人工关闭更新闸门的开关，而这层闸门的作用正是
    # 阻止「在 dev 目录 / 手工前台启动的实例里执行生产更新」。见 docs/operations.md。
    "AGENT_UPDATE_OK",
}

# AGENTS.md §4 路由不变量：越界拒绝统一走 acl.deny，不允许各命令自行 finish 掉
_DENY_RE = re.compile(r"无权限|没有权限|权限不足|无权|permission denied", re.I)
# 端口性评审 P3：给用户看的时间戳统一走 agentcore.tz（含显示层）——宿主机 TZ 与
# AGENT_SCHEDULER_TZ 不一致时 localtime 显示与日键对不上账。tz.py 自身豁免。
_LOCALTIME_RE = re.compile(r"time\.localtime\(")
# env 名形态（用于常量间接读取的识别；f-string 动态键静态不可知，不抓）
_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")


def _iter_guarded_imports(tree: ast.AST) -> set[int]:
    """收集位于 try 块内的 import 节点 id（豁免判定用）。"""
    guarded: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Try):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Import | ast.ImportFrom):
                    guarded.add(id(sub))
    return guarded


def find_nonebot_imports(path: Path) -> list[tuple[int, bool]]:
    """返回该文件里全部 nonebot import 的 (行号, 是否在 try 保护内)。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    guarded = _iter_guarded_imports(tree)
    hits: list[tuple[int, bool]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            modules = [node.module or ""]
        else:
            continue
        if any(m == "nonebot" or m.startswith("nonebot.") for m in modules):
            hits.append((node.lineno, id(node) in guarded))
    return hits


def _literal_str(node: ast.AST) -> str:
    """取字符串字面量/f-string 的静态文本部分（f-string 只取常量段）。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            v.value
            for v in node.values
            if isinstance(v, ast.Constant) and isinstance(v.value, str)
        )
    return ""


def find_permission_finish(path: Path) -> list[tuple[int, str]]:
    """返回直接 finish(权限拒绝文案) 的 (行号, 文本)——应走 acl.deny。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_finish = (isinstance(func, ast.Attribute) and func.attr == "finish") or (
            isinstance(func, ast.Name) and func.id == "finish"
        )
        if not is_finish:
            continue
        for arg in node.args:
            text = _literal_str(arg)
            if text and _DENY_RE.search(text):
                hits.append((node.lineno, text))
    return hits


def find_localtime_uses(path: Path) -> list[int]:
    """返回文件里 ``time.localtime(`` 出现的行号（显示层应走 agentcore.tz）。"""
    return [
        lineno
        for lineno, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        )
        if _LOCALTIME_RE.search(line)
    ]


_NAIVE_DT_METHODS_DATETIME = {"fromtimestamp", "now", "utcnow"}
_NAIVE_DT_METHODS_DATE = {"today"}


def find_naive_datetime_calls(path: Path) -> list[int]:
    """M8 守卫（REVIEW-1e0f5ae..a0a6bb4）：无时区的裸 datetime 形态。

    AST 级检测（按行正则抓不到多行调用、按 unparse 全名匹配抓不到
    ``dt.datetime`` 别名形态）：``<x>.datetime.fromtimestamp`` 带第二位置
    参数或 ``tz=`` 关键字即合规；``<x>.datetime.now/utcnow``、
    ``<x>.date.today`` 一律违规（显示层应走 agentcore.tz.now/today_date，
    与日键同时区）。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    hits: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        owner = ast.unparse(node.func.value).rsplit(".", 1)[-1]
        name = node.func.attr
        if owner == "datetime" and name in _NAIVE_DT_METHODS_DATETIME:
            if name == "fromtimestamp":
                has_tz = len(node.args) >= 2 or any(
                    kw.arg == "tz" for kw in node.keywords
                )
                if has_tz:
                    continue
            hits.append(node.lineno)
        elif owner == "date" and name in _NAIVE_DT_METHODS_DATE:
            hits.append(node.lineno)
    return hits


def _module_env_consts(tree: ast.AST) -> dict[str, str]:
    """全树 ``NAME = 'ENV_NAME'`` 常量映射（值本身是 env 名形态）。

    ``AGENT_ENV_FILE`` 漏文档的成因：读取点是 ``os.getenv(ENV_FILE_ENV, ".env")``，
    文本正则只认引号内的字面量，常量间接形态整体逃检。这里先把常量解出来。
    L11（REVIEW-6745556..d730827）：收集范围从模块顶层扩到 **ast.walk 全树**
    （函数内局部常量 / 类级常量 / 多 target 赋值均可检出）；仍属**静态可知盲区**
    （docstring 明示、守卫不抓）：f-string / BinOp 拼接、``getattr(os, "environ")``、
    ``from os import environ``、``os.putenv``。
    """
    consts: dict[str, str] = {}
    for node in ast.walk(tree):
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        for target in targets:
            if isinstance(target, ast.Name):
                value = _literal_str(node.value)
                if value and _ENV_NAME_RE.match(value):
                    consts[target.id] = value
    return consts


def find_env_names(root: Path) -> set[str]:
    """生产代码（agentcore/plugins/scripts/bot.py）里读取的 env 名。

    AST 级识别两种形态：字面量直读（``os.getenv("X")`` /
    ``os.environ.get("X")`` / ``os.environ["X"]``）+ 常量间接读（任意作用域的
    ``ENV_FILE_ENV = "AGENT_ENV_FILE"`` → ``os.getenv(ENV_FILE_ENV)``）。
    **静态可知盲区**（守卫不抓，新增 env 时勿用这些形态写读取点）：
    f-string / BinOp 拼接键（``os.getenv("AGENT_SSH_KEY_" + alias)``）、
    ``getattr(os, "environ")``、``from os import environ``、``os.putenv``。
    """
    names: set[str] = set()
    targets = [root / "agentcore", root / "plugins", root / "scripts"]
    bot = root / "bot.py"
    if bot.is_file():
        targets.append(bot)
    for target in targets:
        if target.is_file():
            paths = [target]
        elif target.is_dir():
            paths = sorted(target.rglob("*.py"))
        else:
            continue
        for path in paths:
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except SyntaxError:
                continue
            consts = _module_env_consts(tree)
            for node in ast.walk(tree):
                if isinstance(node, ast.Subscript):
                    if ast.unparse(node.value) != "os.environ":
                        continue
                    arg = node.slice
                elif (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and ast.unparse(node.func) in {"os.getenv", "os.environ.get"}
                    and node.args
                ):
                    arg = node.args[0]
                else:
                    continue
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    if _ENV_NAME_RE.match(arg.value):
                        names.add(arg.value)
                elif isinstance(arg, ast.Name) and arg.id in consts:
                    names.add(consts[arg.id])
    return names


def undocumented_envs(root: Path, doc_text: str) -> set[str]:
    """代码读取但 .env.example 未出现的 env（扣除已入档豁免）。"""
    return {n for n in find_env_names(root) if n not in doc_text} - ENV_DOC_EXEMPTIONS


class TestLayering:
    """agentcore 不得 import nonebot（AGENTS.md §1 分层铁律）。"""

    def test_detector_flags_unguarded_import(self, tmp_path: Path):
        bad = tmp_path / "agentcore" / "x.py"
        bad.parent.mkdir(parents=True)
        bad.write_text("import nonebot\n", encoding="utf-8")
        assert find_nonebot_imports(bad) == [(1, False)]

    def test_detector_allows_try_guarded_import(self, tmp_path: Path):
        good = tmp_path / "agentcore" / "x.py"
        good.parent.mkdir(parents=True)
        good.write_text(
            "try:\n"
            "    from nonebot import get_driver\n"
            "except ImportError:\n"
            "    get_driver = None\n",
            encoding="utf-8",
        )
        assert find_nonebot_imports(good) == [(2, True)]

    def test_real_tree_only_documented_exemption(self):
        violations: list[str] = []
        for path in sorted(AGENTCORE.rglob("*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            for lineno, guarded in find_nonebot_imports(path):
                if rel not in LAYERING_EXEMPTIONS or not guarded:
                    violations.append(f"{rel}:{lineno}（guarded={guarded}）")
        assert not violations, (
            "agentcore 出现 nonebot 依赖（分层铁律）："
            + "; ".join(violations)
            + "。平台能力请放 plugins/；确需可选导入须走 try/except 降级并登记豁免表"
        )


class TestAclDeny:
    """权限拒绝必须走 acl.deny，不允许插件自行 finish 掉（AGENTS.md §4）。"""

    def test_detector_flags_direct_deny(self, tmp_path: Path):
        bad = tmp_path / "plugins" / "x.py"
        bad.parent.mkdir(parents=True)
        bad.write_text(
            "async def f():\n    await cmd.finish('无权限')\n",
            encoding="utf-8",
        )
        assert find_permission_finish(bad) == [(2, "无权限")]

    def test_detector_flags_fstring_deny(self, tmp_path: Path):
        bad = tmp_path / "plugins" / "x.py"
        bad.parent.mkdir(parents=True)
        bad.write_text(
            'async def f():\n    await cmd.finish(f"没有权限：{who}")\n',
            encoding="utf-8",
        )
        assert [text for _lineno, text in find_permission_finish(bad)] == ["没有权限："]

    def test_real_tree_routes_deny_through_acl(self):
        hits: list[str] = []
        for path in sorted(PLUGINS.rglob("*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            hits += [
                f"{rel}:{lineno} {text!r}"
                for lineno, text in find_permission_finish(path)
            ]
        assert not hits, (
            "plugins/ 存在直接 finish 的权限拒绝（应走 acl.deny，保证黑名单/日志口径统一）："
            + "; ".join(hits)
        )


class TestUnifiedClock:
    """显示层时间戳必须走 agentcore.tz（端口性评审 P3，防 localtime 复发）。"""

    def test_detector_flags_localtime(self, tmp_path: Path):
        bad = tmp_path / "agentcore" / "x.py"
        bad.parent.mkdir(parents=True)
        bad.write_text(
            "import time\n\n\ndef f(ts):\n"
            "    return time.strftime('%m-%d %H:%M', time.localtime(ts))\n",
            encoding="utf-8",
        )
        assert find_localtime_uses(bad) == [5]

    def test_real_tree_has_no_localtime(self):
        hits: list[str] = []
        for base in (AGENTCORE, PLUGINS, REPO_ROOT / "scripts"):
            for path in sorted(base.rglob("*.py")):
                if path.relative_to(REPO_ROOT).as_posix() == "agentcore/tz.py":
                    continue  # tz.py 自身是实现，豁免
                rel = path.relative_to(REPO_ROOT).as_posix()
                hits += [f"{rel}:{lineno}" for lineno in find_localtime_uses(path)]
        assert not hits, (
            "生产代码仍在用 time.localtime 显示时间（应走 agentcore.tz.fmt_ts，"
            "与日键同时区）：" + "; ".join(hits)
        )

    def test_naive_datetime_detector(self, tmp_path: Path):
        """M8 检测器：无 tz 形态全抓、带 tz 形态全放（多行调用也在内）。"""
        bad = tmp_path / "agentcore" / "bad.py"
        bad.parent.mkdir(parents=True)
        bad.write_text(
            "import datetime as dt\n"
            "from datetime import datetime, date\n"
            "\n"
            "a = dt.datetime.fromtimestamp(1)\n"
            "b = datetime.now()\n"
            "c = date.today()\n"
            "d = dt.datetime.utcnow()\n"
            "e = dt.datetime.fromtimestamp(\n"
            "    1\n"
            ")  # 多行无 tz\n"
            "f = dt.datetime.fromtimestamp(1, tz=dt.timezone.utc)\n"
            "g = dt.datetime.fromtimestamp(1, dt.timezone.utc)\n"
            "h = dt.datetime.strptime('2026-01-01', '%Y-%m-%d')\n",
            encoding="utf-8",
        )
        assert find_naive_datetime_calls(bad) == [4, 5, 6, 7, 8]

    def test_real_tree_has_no_naive_datetime(self):
        hits: list[str] = []
        for base in (AGENTCORE, PLUGINS, REPO_ROOT / "scripts"):
            for path in sorted(base.rglob("*.py")):
                rel = path.relative_to(REPO_ROOT).as_posix()
                if rel == "agentcore/tz.py":
                    continue  # tz.py 自身是实现，豁免
                hits += [
                    f"{rel}:{lineno}" for lineno in find_naive_datetime_calls(path)
                ]
        assert not hits, (
            "生产代码仍有无时区 datetime 形态（应走 agentcore.tz；UTC 明确的"
            "存储层请显式 tz=UTC）：" + "; ".join(hits)
        )


class TestEnvDocs:
    """代码读取的 env 必须出现在 .env.example（M8/M9 复发的文档漂移类）。"""

    def test_detector_flags_undocumented(self, tmp_path: Path):
        pkg = tmp_path / "agentcore"
        pkg.mkdir()
        (pkg / "m.py").write_text(
            'import os\nV = os.getenv("AGENT_TOTALLY_NEW")\n', encoding="utf-8"
        )
        doc = tmp_path / ".env.example"
        doc.write_text("LLM_MODEL=x\n", encoding="utf-8")
        assert undocumented_envs(tmp_path, doc.read_text(encoding="utf-8")) == {
            "AGENT_TOTALLY_NEW"
        }

    def test_detector_passes_when_documented(self, tmp_path: Path):
        pkg = tmp_path / "agentcore"
        pkg.mkdir()
        (pkg / "m.py").write_text(
            'import os\nV = os.getenv("AGENT_TOTALLY_NEW")\n', encoding="utf-8"
        )
        doc = tmp_path / ".env.example"
        doc.write_text("# 注释\nAGENT_TOTALLY_NEW=1\n", encoding="utf-8")
        assert undocumented_envs(tmp_path, doc.read_text(encoding="utf-8")) == set()

    def test_detector_flags_constant_indirect(self, tmp_path: Path):
        """常量间接读取必须检出（AGENT_ENV_FILE 漏文档的成因，2026-10-18）。"""
        pkg = tmp_path / "plugins"
        pkg.mkdir()
        (pkg / "m.py").write_text(
            'import os\nENV_FILE_ENV = "AGENT_INDIRECT_NEW"\n'
            "V = os.getenv(ENV_FILE_ENV, '.env')\n",
            encoding="utf-8",
        )
        doc = tmp_path / ".env.example"
        doc.write_text("LLM_MODEL=x\n", encoding="utf-8")
        assert undocumented_envs(tmp_path, doc.read_text(encoding="utf-8")) == {
            "AGENT_INDIRECT_NEW"
        }

    def test_real_tree_env_vars_documented(self):
        doc = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
        missing = undocumented_envs(REPO_ROOT, doc)
        assert not missing, (
            f"代码读取的 env 未出现在 .env.example：{sorted(missing)}"
            "——新 env 必须同步补文档（.env.example 是该文件的唯一事实源）；"
            "确为死代码/有意不文档化的请加进 ENV_DOC_EXEMPTIONS 并注明依据"
        )


class TestConftestEnvHygiene:
    """M6（REVIEW-1e0f5ae..a0a6bb4）：.env 泄漏源机制化剥离。

    conftest 的 session 夹具在 .env 存在时 load_dotenv 注入全部键；本类锁住
    「DATABASE_URL 一律不在测试进程 environ」。变异复核：删掉 conftest 的
    `_strip_prod_database_url` 夹具 → 本地（有 .env）本用例必红（CI 无 .env
    时为弱断言——本地/CI 的差异本身就是 #91 的教训）。
    """

    def test_database_url_absent_from_test_env(self):
        import os

        assert "DATABASE_URL" not in os.environ, (
            "测试进程 environ 含 DATABASE_URL（生产连接串）——conftest 的 "
            "_strip_prod_database_url 夹具被移除或失效；PG 用例请改用 "
            "TEST_DATABASE_URL，个别用例需要 DATABASE_URL 请显式 setenv"
        )


class TestQQNumberRedaction:
    """入库文本不得携带真实 QQ 号/群号（REVIEW-pr6-3c00145 H2）。

    2026-10-29 PR #6 把真实群号/QQ 号写进样例 jobs.json、文档示例与
    docstring（共 5 处），公开仓库可直接检索。占位惯例是 123456789
    （基线文档既有）。只查 QQ 语义上下文（group:/private:/群 N/QQ N/
    私聊 N），避免时间戳、字面量等纯数字误报；``tests/``（假数据）与
    ``review/``（审计记录，号码另行打码）不扫。
    """

    PLACEHOLDER_NUMBERS = {"123456789"}
    _CTX_RE = re.compile(
        r"(?:group|private)\s*[:=]\s*[\"'`]?[1-9][0-9]{4,10}"
        r"|(?:群|私聊|QQ|qq)\s*[号码]?\s*[：:、\s]\s*[\"'`]?[1-9][0-9]{4,10}",
    )

    @classmethod
    def _hits(cls, text: str) -> list[str]:
        out = []
        for m in cls._CTX_RE.finditer(text):
            num = re.search(r"[1-9][0-9]{4,10}", m.group(0))
            if num and num.group(0) not in cls.PLACEHOLDER_NUMBERS:
                out.append(m.group(0))
        return out

    def test_detector_flags_real_forms(self, tmp_path: Path):
        p = tmp_path / "a.md"
        p.write_text(
            '发到群 1081646667，to: "group:1081646667"，'
            "严禁向私聊（private:815833475）发送，QQ:815833475，"
            "群 `1081646667`",
            encoding="utf-8",
        )
        hits = self._hits(p.read_text(encoding="utf-8"))
        assert len(hits) == 5, hits  # 五种形态全要抓住

    def test_detector_passes_placeholder_and_contextfree(self, tmp_path: Path):
        p = tmp_path / "a.md"
        p.write_text(
            "group:123456789 / private:123456789 / 群 123456789；"
            "超时 999999999 微秒；端口 6099；ROOM_ID=12345678",
            encoding="utf-8",
        )
        assert self._hits(p.read_text(encoding="utf-8")) == []

    def test_real_tree_has_no_real_qq_numbers(self):
        import subprocess

        r = subprocess.run(
            ["git", "ls-files"], capture_output=True, text=True, cwd=str(REPO_ROOT)
        )
        offenders = []
        for line in r.stdout.splitlines():
            if line.startswith(("tests/", "review/")) or not line.endswith(
                (".md", ".json", ".py", ".example", ".yml", ".yaml", ".sh")
            ):
                continue
            path = REPO_ROOT / line
            hits = self._hits(path.read_text(encoding="utf-8", errors="replace"))
            if hits:
                offenders.append(f"{line}: {hits[:3]}")
        assert not offenders, (
            f"入库文本携带非占位 QQ 号/群号（真实号码公开可检索）：{offenders}"
            "——占位用 123456789；新豁免必须在此类中逐个登记并写理由"
        )


def unignored_secrets(root: Path, paths) -> list[str]:
    """paths 里没有被 .gitignore 覆盖的条目（按给定顺序返回）。

    判定口径与 git 一致到「够用」为止：逐行剥注释与空白，命中字面量、`name`、
    `/name`、`name/`、通配 `*name` 都算覆盖；不支持 `!` negate（凭据文件不该有）。
    """
    ignore = root / ".gitignore"
    if not ignore.is_file():
        return list(paths)
    patterns = []
    for line in ignore.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        patterns.append(line.rstrip("/"))
    out = []
    for p in paths:
        tail = p.rsplit("/", 1)[-1]
        covered = any(
            pat == p or pat == tail or pat == f"/{p}" or pat.endswith(f"*/{p}")
            for pat in patterns
        )
        if not covered:
            out.append(p)
    return out


def _broken_json_fences(docs) -> list[Path]:
    """docs 里 ```json 代码块解析失败的文档列表。"""
    import json

    broken = []
    for path in docs:
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"```json\n(.*?)```", text, re.S):
            try:
                json.loads(m.group(1))
            except (ValueError, TypeError):
                broken.append(path)
                break
    return broken


class TestSecretBearingPaths:
    """装着与 .env 同一批凭据的文件，必须和 .env 一样不入库。

    2026-10-28 配置从 dotfile 换成普通文件名 ``config/agent.json`` 之后，
    ``.gitignore`` 里的 ``.env`` 条目盖不住它——``git add -A`` 会把
    ``LLM_API_KEY`` 提交进仓库，而这类泄漏撤不回来。
    """

    def test_detector_flags_ungignored_path(self, tmp_path: Path):
        ignore = tmp_path / ".gitignore"
        ignore.write_text(".env\n", encoding="utf-8")
        assert unignored_secrets(tmp_path, (".env", "config/agent.json")) == [
            "config/agent.json"
        ]

    def test_detector_passes_when_listed(self, tmp_path: Path):
        ignore = tmp_path / ".gitignore"
        ignore.write_text(".env\nconfig/agent.json\n", encoding="utf-8")
        assert unignored_secrets(tmp_path, ("config/agent.json",)) == []

    def test_real_tree_secret_paths_ignored(self):
        missing = unignored_secrets(
            REPO_ROOT, ("config/agent.json", "config/agent.env")
        )
        assert not missing, (
            f"这些持凭据的文件没进 .gitignore：{missing}——与 .env 同纪律，"
            "提交进去等于公开 LLM key / 协议端 token"
        )


class TestDocJsonFences:
    """文档里的 ```json 块必须真是 JSON。

    配置已经 JSON 化，而文档是最常被照抄的载体：deploy-nas.md 的 Home Assistant
    段曾经用 ``ini`` 代码块写 ``KEY=value``，照抄进 agent.json 就是坏文件，而
    故障表现是「启动读不到配置」这种离题很远的样子。
    """

    def _fences(self):
        out = []
        for path in sorted(REPO_ROOT.glob("docs/**/*.md")) + [
            REPO_ROOT / "README.md",
            REPO_ROOT / "AGENTS.md",
        ]:
            for m in re.finditer(
                r"```json\n(.*?)```", path.read_text(encoding="utf-8"), re.S
            ):
                out.append((path, m.group(1)))
        return out

    def test_detector_flags_broken_fence(self, tmp_path: Path):
        doc = tmp_path / "d.md"
        doc.write_text('```json\n{"a": \n```\n', encoding="utf-8")
        assert _broken_json_fences([doc]) == [doc]

    def test_real_tree_json_fences_parse(self):
        docs = [p for p, _ in self._fences()]
        broken = _broken_json_fences(docs)
        assert not broken, f"这些文档的 ```json 块不是合法 JSON：{broken}"
