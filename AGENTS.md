# AGENTS.md —— 交接文档（给下一位接手的人 / Agent）

本文件是**开工前必读**：项目是什么、边界在哪、改代码的硬性纪律、以及历史上踩过的坑。
面向"要动手改这个仓库"的人（或 Agent），不替代 README（用户视角）与 CONTRIBUTING（提交规范）。

---

## 1. 一句话与分层

YunBot（QQ 机器人 Agent）：**OneBot v11 协议端 ↔ NoneBot2（反向 WS）↔ 本仓库**。LLM 走 OpenAI 兼容接口，
从 `.env` 读 base_url / model / key，**不绑死任何供应商**。

```
┌ OneBot v11 协议端（局域网）  ── 反向 WebSocket ──┐
│                                                  ▼
│  plugins/qq_agent_adapter/   ← 薄适配层（唯一依赖 NoneBot 的地方）
│    matcher.py     路由/ACL/防抖/并发闸门/发送
│    pipeline.py    payload 组装、引用+转发解析、图片管线、最近图片缓冲
│    outbound.py    长回复分层投递（单条/合并转发/文件）+ 出站节流
│    group_context.py  群聊上下文环形缓冲（可选）
│    debounce.py    按 chat+user 防抖合并
│    lifecycle.py   停机顺序编排（scheduler → flush → aclose）
│    wakewords.py   唤醒词加载/匹配/剥离（触发与剥前缀共用）
│    acl.py / sink.py / admin.py / memory_route.py / scheduler 接线
│                    │
│                    ▼
│  agentcore/        ← 纯 Python，**不得 import nonebot**
│    llm/ embedding/ loop/ personas/ skills/ memory/ rag/
│    workspace/ backup/ scheduler/ budget/ safety.py multiagent/(空壳)
└─ tests/  review/  scripts/  data/(运行时产物，gitignore)
```

**分层铁律**：`agentcore` 保持 NoneBot 无关（可单测、可复用）；`plugins/` 只做平台适配。
平台相关的东西下沉到 `agentcore` 会让全部单测失效。
**唯一既存豁免**：`agentcore/skills/file_sender.py` 对 nonebot 做的是受保护的可选导入
（`try/except` + 降级为 `None`，`REVIEW-679c9b3..c472e56` L11），不要按本铁律"修复"它；
新代码仍不得在 `agentcore` 新增平台依赖（要平台能力就写进 `plugins/`）。

---

## 2. 工作纪律（硬性）

1. **先分级再动手**：Low（笔误/文案）→ 直接改；Medium（局部逻辑/契约/边界）→ 说明方案再改；
   High（安全边界、数据丢失、并发/生命周期、schema 迁移）→ 先给出**可复现证据**与方案，再改。
2. **AC 先行**：改之前写清"怎么算改好了"（一条可执行的验收命令或断言），改完必须真的跑过。
3. **只报可验证的结论**，并标注等级：
   - `verified` — 本次实际运行/复现得到（附命令与输出摘要）
   - `high` / `low` — 静态阅读代码得出的高/低置信推断
   - `unknown` — 无法在当前环境验证（说明为什么）
   **绝不编造测试输出、日志、行号或"已修复"结论**；没跑过就说没跑过。
4. **不要自动 commit / push**。本仓库的推送**只在用户明确要求时**执行；改完把 diff 与验证结果摊开即可。
   **分支纪律（2026-10-16 起）**：`main` 始终保持可发布；每个版本从 `main` 切 `release/<version>`（当前 `release/1.1.0`），
   后续每次更新**开新分支**（`release/<下一个版本>` 或 `feat|fix/<主题>`）再合回 `main`，不直接在 `main` 或旧 release 分支上持续堆提交。
   版本号以 `pyproject.toml` 为准（PEP 440：`1.0.3b1` = beta），发版流程见 `CONTRIBUTING.md` 的「版本与分支管理」。
5. **最小改动**：不顺手重构、不批量改风格、不动与本任务无关的文件。历史行为要有意识保留
   （若确实要改语义，必须在 `review/FIX-*.md` 或 BACKLOG 里写明"从 X 改为 Y"与理由）。
6. **文档随代码同步**：改了行为就改 README / `docs/` / BACKLOG 里的对应描述与数字（README 是入口，细节在各主题文档）；注释只写"为什么"，
   不写"做了什么"（代码本身已经说了）。
7. **测试要能抓 bug**：新增/修改用例后，把实现**故意改坏**跑一遍，确认用例**真的失败**再还原
   （本仓库大量历史用例是"恒真断言"，详见 §5）。变异复核先跑**相关测试文件**（秒级，反馈快可以多变异几轮）；
   只有横切面（权限/ACL、store 契约、schema、并发/生命周期）判定"是否有任何用例覆盖"时才用全量套件——
   单文件变异可能假阴性（§5 有实锤）。
   回归用例**放进被测模块对应的主题测试文件**（文件头注明来源评审），不再按评审轮新开 `test_review_*` 批次文件；
   双实现行为断言只加在 `tests/test_store_contract.py`，`test_pg_store.py` 只收 PG 独有面（DDL/索引/池/损坏数据）。

---

## 3. 环境与常用命令

```bash
uv sync --locked --extra dev   # 按 uv.lock 装依赖，且校验 lock 新鲜度（与 CI 一致；无 uv 时退回 pip install -e ".[dev]"）
cp .env.example .env      # LLM_BASE_URL/API_KEY/MODEL、DATABASE_URL、协议端鉴权等全部 env 驱动
docker compose up -d db   # PostgreSQL + pgvector（M1+ 需要）

# 全量默认套件（~2 分钟：110 文件 4169 条，PG 用例跳过；2026-12-05 实测）
.venv/bin/python -m pytest -q

# 带 PG 的完整套件（PG 用例是真的建表/TRUNCATE，绝不能用生产库）
TEST_DATABASE_URL="postgresql://qqagent:qqagent@127.0.0.1:5432/qqagent_test" \
  .venv/bin/python -m pytest -q

# 仅 PG 契约测试
TEST_DATABASE_URL=... .venv/bin/python -m pytest tests/test_pg_store.py tests/test_store_contract.py -q

# 需要临时验证库时（固定名 yunbot_scratch，验证完删掉）
export $(grep -E '^DATABASE_URL=' .env | head -1) && .venv/bin/python scripts/scratch_db.py create --yes
```

**分级测试策略（2026-11-01 定夺：套件已 3400+ 条，"每步全量"不再成立）**——迭代中按改动面选范围，
**git commit 前本地全量跑一次**（约 80s）+ CI 全量兜底，一次改动只付一次全量成本：

| 改动面 | 迭代中跑什么 | 量级 |
|---|---|---|
| web 页面纯展示（CSS/HTML 结构/文案） | `pytest tests/test_web.py -k "page or literal or self_contained or class_names or wired or aligns"` | 秒级 |
| web 页面 JS（`_PAGE` 的 `<script>`） | 上述子集 + `pytest tests/test_web.py::TestModalJs`（node --check + DOM shim——**pytest 完全看不到 JS 语法错误**，实测引号错配进过一次 main） | 秒级 |
| 单模块（`plugins/xxx.py` / `agentcore/xxx.py`） | 对应主题测试文件（命名约定：`web.py↔test_web.py`、`group_context.py↔test_group_context.py`……），拿不准就 `pytest --collect-only -q <file>` 看看 | ~10s |
| agentcore 横切（`loop/engine`、`memory/store`、`boolenv`、`tz`、`safety`、`workspace/runner`） | **全量**（这些被几十个模块依赖，子集判断不了波及面） | ~80s |
| schema/迁移/备份恢复/归档 | 全量 + `TEST_DATABASE_URL` 套件（§4 不变量表的对应行） | 更久 |
| 纯文档（README/docs/BACKLOG/AGENTS） | 无测试面；`check_review_docs.py`（动了 BACKLOG 计数相关还要 `--write-stats`） | 秒级 |

配套口径：**变异复核**同样先跑相关文件（改坏→红→还原的循环秒级才做得起多轮）；横切面判定"是否有任何用例覆盖"
才用全量。**提交/合并门禁不变**：commit 前本地全量绿 + ruff 双绿，CI 全量兜底——分级省的是**迭代中**的重复全量，
不是门禁。

**测试库策略（2026-10-15 定夺）**：测试库**必须是空库**，不要从生产库复制数据过来。
① DDL 错误在老库上永远测不出来（`CREATE TABLE IF NOT EXISTS` 是 no-op，正是 A2 的
`ba0b33f` 让 CI #43 全线红的成因，见 §5）——测试库要与 CI 的
`pgvector/pgvector:pg16` service **等价**（全新空库 + 同一套 DDL）；② 生产库是 624MB
真实用户隐私数据，复制一份等于多一份泄漏面与备份责任，而功能上并不需要：空库完全够
验证 store 双实现（`clear_persona_growth` 的 PG 实现即在新空库 + 变异复核下验证通过）。

- `qqagent_test`：**唯一**的测试库，跑测试前可 `DROP`/`CREATE` 重建保证 CI 等价
- `scripts/scratch_db.py create --yes`：临时验证一律用它（固定名 + `WITH (FORCE)`），
  **不要**再手工起名建库（`qqagent_scratch_contract`/`yunbot_pgtest`/
  `qqagent_freshtest` 三个手工库已于 2026-10-15 清理）
- conftest 有硬断言：`TEST_DATABASE_URL` 不得等于 `DATABASE_URL`，且库名必须含
  `test`/`scratch`，否则拒绝跑破坏性测试

```bash
# 性能/泄漏基线（默认跳过）
RUN_PERF=1 .venv/bin/python -m pytest tests/test_perf.py -q
.venv/bin/python scripts/perf_baseline.py          # 与 perf/baseline.json 比对，劣化退出码 1

# Lint / 格式（CI 两者都门禁）
.venv/bin/python -m ruff check agentcore plugins tests bot.py scripts
.venv/bin/python -m ruff format --check agentcore plugins tests bot.py scripts

# 静态类型（CI 门禁；只查 agentcore，配置见 pyrightconfig.json）
.venv/bin/pyright agentcore

# 评审产物自检（归档 review/ 报告前必跑；pre-commit/CI 同款）
.venv/bin/python scripts/check_review_docs.py               # 索引完整/产物位置/文档地图（秒级）
.venv/bin/python scripts/check_review_docs.py --check-stats # 追加实跑 pytest 核对 BACKLOG 计数块
.venv/bin/python scripts/check_review_docs.py --write-stats # 测试数变化后重新生成 BACKLOG 计数块
```

- **`ruff` 版本必须与 `pyproject.toml` 的 pin 一致**：本地版本漂移会导致"本地绿、CI 红"或反之。
- **验收以 CI 为准**（`.github/workflows/ci.yml`：ruff check + ruff format --check + pytest，
  并起 `pgvector/pgvector:pg16` service 导出 `TEST_DATABASE_URL`）。本地绿 ≠ CI 绿。
- CI 运行查询（无需登录）：
  `curl -s https://api.github.com/repos/Xiaji-yu/yunbot/actions/runs?per_page=3`。
  查具体日志需要 `gh` 登录（匿名拿不到）。

---

## 4. 必须守住的不变量（改代码前先对照）

| 领域 | 不变量 |
|---|---|
| 配置 | 全部通过 `.env`：`LLM_BASE_URL/API_KEY/MODEL/…`、`LLM_FALLBACK_*`（可选）、`EMBEDDING_*`。**禁止**在代码里加供应商预设分支。**布尔 env 统一走 `agentcore/boolenv.py`**（`env_flag`/`env_bool`/`parse_bool`）：认出 `1/true/yes/on` 与 `0/false/no/off`（大小写与首尾空白不敏感），空值取默认，**认不出的值告警一次后取默认**——旧写法让 `disabled` 之类静默按开启，运维以为关了实际开着且日志无痕（L7，REVIEW-ee39c8e..e55cab5）。新增开关不要再内联 `raw not in {...}`。web 受控回写（`AGENT_WEB_WRITE=1`+CIDR）由 `settings_spec.py` 的 `ENV_SPECS`（`.env`，185 键，18 个设置簇）+ `config_yaml.py` 的 `YAML_SPECS`（`config.yaml` 标量）单一 schema 驱动；可写 115 env + 30 yaml；簇开关关闭时同簇非 gate 键**后端也拒写**（409）；聊天模型另有 `data/llm-providers.json`（0600，OpenAI/Anthropic 双协议，key 只写不回显，首次启动从 `LLM_MODEL(S)/FALLBACK` 迁移），**凭据/URL/ACL/权限级别/写面门禁/数据保留期/日志正文开关/SSRF 白名单/结构路径刻意不可写**（走 SSH；例外：`SEARCH_API_KEY`/`SEARCH_BASE_URL`/`EMBEDDING_BASE_URL`/`EMBEDDING_API_KEY` 四个凭据改在 web「模型」标签可写，只写不回显、改后重启生效；搜索另走 `data/search-providers.json`（0600，多源 CRUD + 按顺序 fallback，env 单配置为回落兼容），均与 llm-providers 同源）。写入只改配置文件介质（文本级逐键补丁，保注释）+ 同步 `os.environ`/budget/LLM 活跃位；`live=False` 的键返回 `boot` 并在页面提示重启。读取仍全部走 env/启动装配，不改变 env > config.yaml > 默认的优先级模型 |
| 路由 | 私聊直接响应；群聊**只认唤醒词（`AGENT_WAKE_WORDS`）或 @机器人**（`/` 命令通道除外——on_command 直达无需唤醒词，与聊天响应通道是两条面）。旧 `ai/!ai//ai` 前缀已移除，不要恢复；触发判定与剥前缀共用 `wakewords.py`。用户黑名单 `BLOCKED_USERS` 在 `acl.is_allowed` 内统一生效（**superuser 豁免**）：命中者静默拒绝只记日志，其余越界明说——拒绝统一走 `acl.deny`，新命令别直接 `finish("无权限")` |
| 存储双实现 | `InMemoryMemoryStore` 与 `PgMemoryStore` 必须**语义一致**，由 `tests/test_store_contract.py` 参数化锁死；静态一致性（方法覆盖面/签名/共享辅助函数）由 `tests/test_store_parity.py` 锁死。改任一侧必须两侧都改并跑带 `TEST_DATABASE_URL` 的套件 |
| Schema 迁移 | **记忆库**的 DDL 唯一来源是 `agentcore/memory/migrations/*.sql`（经 `migrate.py` 以 advisory lock + 每迁移事务应用并记入 `schema_migrations`，`tests/test_migrations.py`）。**登记在案的例外**：群统计四表（`STATS_TABLES`：`group_msg_daily`/`group_word_daily`/`group_reviews`/`group_messages_raw`）仍由 `groupstats/store.py`、`raw.py` 在 `init()` 时 `CREATE TABLE IF NOT EXISTS` 自建，**不受校验和/版本守卫覆盖**（纳入版本链见 BACKLOG §2.8；表集合由 `test_stats_tables_match_embedded_ddl` 锁住）。**已应用的迁移文件不可再改**（校验和会拒绝启动）；结构变更必须新增迁移并在 `MIGRATIONS` 注册。版本守卫拒绝"库比代码新"与账本空洞；启动遇 `MigrationError` **fail-closed**（不降级内存）。破坏性迁移默认不执行，需 `allow_destructive`（CLI 双开关）。去重/唯一索引/vector 维度/HNSW 属幂等修复步骤（`schema_repair.py`），不占版本号。备份的 pg_dump/JSONL **排除 `schema_migrations`**，pg_dump 另写 `.schema.json` sidecar，`restore` 默认拒绝恢复比代码新的库（`--allow-newer-schema` 才放行） |
| 非正 limit/top_k | 所有 `limit` / `top_k` 参数：非正值 → **空结果**（不是"去掉最后 N 条"，也不是 DB 报错） |
| 记忆作用域 | 会话键命名空间化（`p:<uid>` / `g:<gid>:<uid>`）；facts 按 `(user, session)` 作用域隔离 + 同作用域内容去重；`list_facts` **最新优先**。人格解析：群聊 `group_persona`（群级，群内共享）> `user_state.persona`（用户级，跨群）> md 默认；私聊无群层。群人格仅 SUPERUSERS 可改（web 写面 + QQ 群命令），非超管静默 + 日志 |
| KB | `kb_add_chunks` 同来源内容去重（含批内去重），返回**实际写入条数**；蒸馏水位线 = **最新一条** distill 来源记录的进度 |
| 不可信内容 | 外部文本（引用/转发/网页/检索结果/知识块/长期事实）进 prompt 前必须过 `agentcore/safety.py` 的围栏与 `rag/sanitize.py` 的脱敏；围栏行本身不得被内容闭合。**【超级管理员私聊与 trusted 任务完全可信】**（2026-11-02）：superuser 私聊通道与 trusted cron 轮次免除指令防御性围栏——引用/转发/长期事实/相处成长/历史摘要以及本地运维命令（run_shell/run_command/log_tail/docker_* 与五个主机状态技能 system_status/proc_detail/disk_usage/port_check/service_status）回显直接作为完全可信上下文直通，确立最高执行权 |
| 沙箱 | `agentcore/workspace/runner.py` 命令白名单：**无 shell**、禁 `|;&><` 与换行；`zip`/`curl` 等分支对参数逐项校验（曾经有 `-T -TT` RCE 与裸内网地址 SSRF）；IP 判定含私网/回环/链路本地/保留段/`100.64.0.0/10`。2026-09-30 起含只读运维命令（A 组免参数：ps/top(须 `-b`)/free/df/du/uptime/uname/nproc/whoami/id/netstat/lscpu/vmstat/iostat；**专属校验组**：`pidstat`（拒 `-e`——sysstat 的 `-e <程序> <参数>` 是执行任意程序，白名单其余采样 flag 按 arity 消费取值 + 严格数字位置参数，REVIEW-e079b8d..3a3ce4a H1）、`pmap`（仅 `-x/-d/-q/-p` + 数字 pid；拒 rc 文件写面 `-n/-N/-C`——`pmap -n` 实测落 `.pmaprc`，同上 M1）；B 组白名单：ss 仅展示/过滤 flag 且拒 `-K/--kill` 断链路（REVIEW-3ce6e0a..de09478 H1）、systemctl 只读子命令且拒 `--host/-M`、journalctl/dmesg/hostname 只读 flag、swapon 仅 `--show/-s/-v`（拒 `-a/-d/-p` 与设备参数）、systemd-cgtop 须 `-b` 批量模式（且拒 `--machine/-M` 的独立、粘连与缩写形态，与 systemctl 同口径）；**`kill` 与 systemctl 动作类子命令在 run_command 刻意不放行**（重启走 `reboot.py`）。内网设备只读诊断走独立 `ssh_run` skill（host/凭据仅来自 `.env`、远端命令表写死、密码不进 argv/日志、结果过 safety 围栏才进 prompt、known_hosts 不得落在 fs 可写工作区内） |
| 信任模型（where 轴） | 2026-11-01 起（AC-group-guest-mode D1）：**superuser-only 技能注册即自动视为「仅私聊」**（`SkillRegistry.register` 的 `sessions` 缺省按 permission 推导，31 处既有注册零标注即收窄）——群聊 schema 里不可见，execute 拒绝与 unknown 同文案（无探测口）+ WARNING 含会话键；群内加开走 `AGENT_GROUP_EXTRA_SKILLS`（csv，只对 private 生效，典型=只读运维类）。访客面准入四标准：确定性/资源有界、按 user 隔离、无持久化副作用（reminder 例外=按 user 隔离+条数上限）、输出过围栏脱敏。**守卫**：`tests/test_group_guest.py::TestGuestSkillDrift`（源码 AST 的 superuser 注册集与 features-skills.md 标注双向 diff 为零）+ `TestSecretPathGuards`（敏感路径 gitignore）。cron 的 agent_turn 以 `cron:<job_id>` 伪用户（非超管）+ `unattended` 标记执行（REVIEW-63f9444..858afcc M2/M3 收窄：私聊目标也不例外）→ 无人值守轮次默认看不到 superuser 技能、不写任何用户的成长层；群目标另有投递白名单（fail-closed）。**AC-cron-superuser-only / AC-cron-trusted（2026-11-02）**：提醒/定时任务面整体收窄 superuser（`reminder_*` 三技能显式 `sessions="all"`，超管群聊可用；`/cron`、`/openclaw` 命令放开 superuser 群聊）；job 带 `trusted: true` + `owner`（`/cron add` 自动写入操作者）时，到点轮次以 owner 作**权限身份**（context `perm_user_id` → get_schemas/execute 判定用，superuser 技能可见可调；handler 调用期间经 `permission_identity` ContextVar 让 `is_superuser()` 也认可 owner——2026-11-05 修复「看得见、调不动」，生产「每日备忘录推送」fs_read 曾被 handler 二次校验拒成「无权限」），数据身份仍是伪用户（会话键/预算/growth 跳过/handler 收到的 user_id 全不变），每次执行记 `cron_trusted_run` 审计；trusted 与 owner 任一缺失 fail-closed 按伪用户。被动投递类技能（发文件/图片）在无人值守轮次经 context `delivery_user_id`/`delivery_group_id`（解析自 job.to）投到目标会话 |
| 权限级别 | 服务器操作类技能**只对 SUPERUSERS 开放**（schema 过滤 + handler `is_superuser` 双层——registry 层曾被 config.yaml `superusers: ["*"]` 通配击穿即 P0，该段已移除，勿恢复任何形式的 yaml superusers，含 env 层 `SUPERUSERS=*`，见 permissions.py 注释与 test_permissions.py 锁）；级别 `AGENT_PERMISSION_LEVEL`（low/medium/high，缺省 medium，`agentcore/skills/levels.py` 单点判定）只调节管理员上限：low=只读（run_command 经 `readonly_only` 拒 curl），medium=+写工作区/解压打包（`extract`/`pack_zip`，标准库实现 0600 落盘，2026-10-18 起取代外部 zip/unzip/tar）/服务容器控制（自保护：`service_ctrl` 拒自身 unit、`docker_ctrl` 拒 `PG_CONTAINER` 与自身容器，识别靠 `/proc/self/cgroup`，名字形态经 docker ps 映射补通道）+杀进程（两段确认）+构建脚本+db_query+`npm_update`（`AGENT_NPM_GLOBAL_PACKAGES` 登记表制全局包更新：LLM 只能精确选表内条目〔含 GitHub shorthand〕、真实 HOME 尊重 `~/.npmrc` prefix、不强制 `--ignore-scripts`，空表不注册；写入全局 prefix 不可回退），high=+`run_shell`（bash -c，**「无任意命令」不变量的唯一显式例外**，最小环境执行防 key 泄漏、120s 杀进程组、审计留 uid+全文）。注册期按级别过滤（低级别 schema 不可见）+ handler 内 `at_least` 复查双层；registry 对无权限者返回与 unknown 同文案（无探测口）；级别键**不进 web 写面**。旧目标白名单四键（`AGENT_SYSTEMCTL_UNITS`/`AGENT_DOCKER_CONTAINERS`/`AGENT_KILL_PATTERNS`/`AGENT_BUILD_SCRIPTS`）已移除，不要按旧文档恢复。`run_build_script` 的「没有内容权」**不成立**（同档 fs_write 可写 scripts/）：fs.write 0600 原子写剥执行位 + 解压产物一律 0600（extract 技能；外部 zip/unzip/tar 已退役——历轮 4 个 H 全部源于「Python 预扫描 vs 外部解压行为」语义鸿沟，REVIEW-6745556..d730827 H1）+ 输出围栏是真实防线（REVIEW-de09478..workdir M1）。**registry.execute 的 `name` 形参必须保持 positional-only（`/`）**：技能参数若叫 `name`（如 run_build_script/pack_zip），非 positional-only 时与关键字实参冲突 → 函数绑定期 TypeError、handler 内 try 兜不住，技能永远执行失败而直调 handler 的测试全绿（2026-10-18 发现修复） |
| 出站投递 | 长回复分层（单条 → 合并转发 → 文件）；**结果不确定时绝不重发**（超时/断连 → `FILE_UNCERTAIN`，见 `is_uncertain_send_error`）；合并转发段数超上限先"重打包"而不是逐条刷屏 |
| 停机 | 顺序固定 `scheduler → debounce flush → store.aclose`，且幂等（反了会在连接池关闭后 flush，重启必丢消息）；flush 有 `AGENT_SHUTDOWN_FLUSH_TIMEOUT`（默认 30s，0 = 不限）deadline——flush 要过全局 LLM 闸门，无界等待会被 systemd SIGKILL 反而全丢 |
| 成本 | LLM/embedding 调用上报 usage；预算软上限到点直接返回未发送结果（该分支**不打 WARNING**，是设计而非 bug） |
| 进程重启 | `/reboot`（superuser 直执行）与 web `/api/reboot`（写门禁+两段确认）共用 `reboot.py`：执行链 **C 外部白名单命令 → B 预校验后自替换（`os.execve` 只带 `bot.py` 启动时抓的出生环境快照，`.env` 派生值由新进程从文件重读）→ A 退出等 supervisor**，每步失败有退路；均先跑 `lifecycle.shutdown_agent`（幂等）并等回复发出；裸 nohup 部署退到 A 会死亡，README 有警示。**reboot.py 的 `on_command` 是模块级注册，必须由 `_load_plugin_modules()` import**（2026-09-30 漏接线事故：私聊 /reboot 落给聊天响应器；回归测试锁注册+路由）。`/reboot` 另有「重启完毕 + 耗时」回执：perform_reboot 前把目标会话+起始时间原子落盘 `data/reboot-notice.json`（`AGENT_REBOOT_NOTICE_FILE` 可覆盖），新进程由 `driver.on_bot_connect` 一次性消费，发回原会话；web 重启无会话上下文不回执。**execv 不允许继承当前 environ**：`load_dotenv()` 是 override=False，旧进程早已把旧 `.env` 注入 `os.environ`，继承即把旧值带过重启且新进程刷不掉（2026-10-12 事故：改 `.env` 加白名单群后 /reboot，戳一戳 ACL 读的仍是旧白名单；修复 `agentcore/env_snapshot.py`，回归见 BACKLOG §6.5）。带 systemd `EnvironmentFile=.env` 的部署除外——.env 内容由 systemd 在 unit 启动时进环境层，改 `.env` 仍需 `systemctl restart` |
| Web 总览 | `/agent-web` 默认只读；受控写入面（D2-1）**默认整体不挂载**，需 `AGENT_WEB_WRITE=1` + CIDR 白名单（见「配置」行）；未配 `AGENT_WEB_TOKEN` 则整个面不挂载（fail-closed）。**登录门（2026-10-31 起）**：登录页一次输 token + 2FA 码（写面开启时 TOTP 必填；只读部署纯 token）→ `POST /api/login` 签发服务端记账的**会话凭证**（`secrets.token_urlsafe(32)`，默认 12h，`AGENT_WEB_SESSION_TTL_MIN` 可调下限 5）；**原始 token 只能调 /api/login，数据面（读+写）一律只认会话**——否则 2FA 被绕过、写面退回单因素（`test_raw_token_cannot_access_data_plane` 锁）；会话存 sessionStorage + `Authorization: Bearer`（**不接受 URL query**）；`POST /api/logout` 作废服务端记录；登录 2FA 失败按源 IP 15 分钟 5 次锁定（H4 爆破面随 2FA 前移），失败/锁定记审计、成功不记（防刷屏 recent 面板）；token 比较恒时 `secrets.compare_digest`。写操作不再逐个收 2FA，但**两段确认保留**（challenge HMAC 绑定 nonce+键+新值+5 分钟时效，保证「确认框显示的值=实际写入的值」+ nonce 单次防重放）+ 审计 + 改前备份不变。**弹窗是真 modal（2026-10-31）**：点蒙层一律不关闭、ESC 对有未保存修改的编辑框只提示、编辑框「取消」有修改时 2.5s 内两次点击才丢弃；保存前的二次确认把编辑表单暂存（DOM 节点摘下存内存），取消确认/写入失败带已填值原样恢复——`tests/modal_dom_test.js`（node+DOM shim，28 断言）由 `TestModalJs` 挂载，**页面 JS 的语法/行为错误 pytest 抓不到**（引号错配实测进过一次 main），有 node 的环境必须跑这两个用例。备份下载是唯一票据例外：POST 确认后下发一次性 HttpOnly 票据（90s / 单次 / 绑定文件名与来源 IP），浏览器原生 GET 流式取文件（票据不进 URL，避免 183MB 进 JS Blob）；`agent.max_iterations`（「模型与 LLM」簇的「思考步数」）是 config.yaml 里唯一热更新的键（写入后同步运行中 engine，无需重启）；可选 `AGENT_WEB_ALLOW_CIDRS` 源 IP 白名单（登录口同样受约束）；响应体**不得**含 api_key/base_url/消息正文——**例外：日志查看面**（`/api/logs*`，2026-09-29 管理员决策展示原始日志，matcher 的 `[msg]`/`[reply]` 行含正文前 200 字，`docs/operations.md` 与 README 运维速查均已提示勿分享截图）**、provider 管理面板**（后者仅鉴权 web 设置面返回完整 endpoint；`model_status()`/current_model skill 只含模型名与 endpoint host）**与记忆点选详情**（`GET /api/memory/nebula/item`，只有用户点开某个点时返回**那一条**记录；每次查看记 `nebula_item_viewed` 审计只含 entry+id 不含正文；聚合面 `/api/memory/nebula` 仍不含正文，用户标识只出 4 位哈希）。顶层标签：总览/设置/**定时**（cron/提醒表单：名称/频率/内容/路由/trusted，写 jobs.json 热加载，两段确认 + 审计 + 改前备份）/**主动**（沉默检测器状态 + 全参数编辑，两段确认 + 审计 + 改前备份）/ **模型**（provider CRUD + M3 Embedding〔改后重启生效〕/ M4 多搜索源 CRUD〔按顺序 fallback，key 只写不回显、**保存后即时生效**（每次调用热读）〕，2026-10-20 从设置 llm 簇搬入、2026-10-21 增 embedding/搜索配置，设置里只留跳转指引）/**人格**（导入/编辑/删除，审计 + 覆盖前备份，正文 ≤20000 字，default 拒删）/**记忆**（星云视图 `/api/memory/nebula`：三层分簇〔事实按用户 / 知识块按来源 / 会话带时间轨道〕+ 分层抽样 3000〔每源 1–40，配额轮转保证不缺源〕+ 60 s 缓存；**只回计数与布局**——不含 messages/facts/chunk 正文、embedding 与群号，用户簇标签为 4 位哈希；确定性布局不随刷新漂移；不跟 5 s 轮询，SWR 只有进入视图/手动 `?refresh=1`；连线只画**归属**〔成员→簇核，每簇 ≤6 条〕，簇核大小/亮度按簇真实总量 log 缩放——没有 embedding 就没有语义连线，别加随机连点；交互=拖动旋转/滚轮缩放/悬停概览/点击详情〔详情走 `/api/memory/nebula/item`，会话只取 user+assistant、最近 8 条〕）/**备份**（本地备份列表 + 最新年龄/磁盘/镜像状态；立即备份、删除非最新一份、下载均两段确认 + 审计，校验为只读动作——审计 + 并发互斥；下载内容是 pg_dump 明文，恢复仍只走 CLI）。TOTP secret 存 0600 文件 `data/2fa-secret.json`（`agentcore/totp.py`，仅 superuser **私聊**经 `/2fa` 获取码）。加写入功能前必须同时补审计（`agentcore/diagnostics.py`）+ 改前备份（2FA 已由登录会话统一承担，不再逐操作收码）；每加一个 env 必须同步 `settings_spec.ENV_SPECS`（`tests/test_web.py::test_schema_covers_env_example_and_invariants` 会红） |
| 历史预算 | 单 turn 历史按 `agent.history_token_budget` 保守估算裁剪（保留最新后缀）；掉出窗口的消息滚动压缩进 `sessions.summary`（水位 `summary_upto_id`）。**摘要源自用户内容 = 不可信**，注入 system prompt 必须过围栏；摘要失败不得影响当轮回复。**历史有时间维度**：`get_history_window` 带内部 `ts`——每条历史 user/assistant 消息进 prompt 时转成自解释的发送时间前缀（同日 `（此消息发送于 HH:MM）`/跨日 `（MM-DD HH:MM）`，`ts` 本身不进 messages；2026-10-26 二次修正：第一版裸 `（HH:MM）` 被模型当成当前时间并模仿格式，故措辞必须自解释且工作流里点破「历史前缀≠当前时间」），**前缀计入预算**（`_HISTORY_PREFIX_TOKENS` 津贴——前缀在投影阶段才拼而估算跑在之前，不加津贴 200 条短消息实测低估 162%，M10 REVIEW-4d5c1b8..63f9444），历史窗口另有**时间边界** `agent.history_max_age_hours`（默认 72h，0=关闭）：超龄原文在预算裁剪前丢弃（至少保留最新 1 条）并交给滚动摘要；保留窗口的最后一条距今超过 `agent.history_stale_after`（默认 6h，0=关闭）**或最早一条**超过时注入「对话时间线」警示——只标注不设边界时，闲置数天的旧轮次仍会被模型当成"刚才"引用（2026-10-13 / 2026-11-21 线上事故，BACKLOG §6.7/§6.22）；跨日前缀带相对间隔（`（此消息发送于 11-13 02:47，8 天前）`）；`summary_enabled: false` 时仍通过 `get_history_window` 取 ts 应用年龄边界，但不做 token 预算裁剪与摘要。**prompt 时效锚点含日期+星期+时刻**（`tz.today_anchor`），且工作流给出「时间背景」（当前日期/星期/时刻 + 历史消息各自的发送时间）：需要时间感时参考、精确时刻再调 `now`/`date_calc`、拿不准不给具体时间，**回复不得主动加时间戳/模仿历史前缀格式**（`_strip_imitated_time_prefix` 兜底剥离；2026-10-26 线上：凌晨 3:24 说成「离 14:30 还有十几分钟」差 11 小时，同日两次回复被加上「（08:43）」「（11:20）」时间戳） |
| 渲染字体 | 本机渲染（rank/cloud/review/overview/table/text_card/help_render）默认字体 `data/fonts/屏显臻宋-瘦金风格.ttf`（GB2312 量级展示字体，2026-10-31 起从 Noto/wqy 换入），全字面兜底 `wqy-zenhei.ttc`。**动态文本（昵称/词云词/LLM 输出、含 ▲▼°/假名的片段）必须走 `agentcore/render/fonts.py::font_for`**：Pillow 无逐字形回落，屏显臻宋缺的字形渲染成零墨迹空白（不是豆腐框，图上无声丢字）；固定文案核对过字面后可直接 `font()`。屏显臻宋无粗体字面，bold 与常规同链——层级靠字号/斜纹表达，不靠字重。机器人图片左上角统一复用 `AGENT_BOT_NICKNAME`，品牌栏/品牌行走 `agentcore/render/branding.py`；文字卡片内嵌表格必须关闭内层品牌栏，避免双水印 |
| 容器化 | `Dockerfile` + compose 的 `bot` 服务是与宿主机部署**并列**的第二条路，差别只在 supervisor（`restart` + `init: true` 替代 systemd；`/reboot` 的 A 步由容器重启等价替代）。**沙箱收敛**：容器内不依赖 systemd、不碰宿主机——`systemctl`/`journalctl`/`dmesg` 一律拒并返回说明文案（判定走 `agentcore/runtime_env.py` 的 `in_container()`，且必须走在 `shutil.which` **之前**，否则退化成「命令不存在」的误导错误、模型会换参数重试白烧 token）；`action_skills` 的 `service_ctrl`/`docker_ps/logs/stats/ctrl` 同样按语义拒（`run_action`/`run_readonly` 不经 `runner.permitted()`，runner 层覆盖不到，2026-10-27 补齐）；`/reboot` **跳过 C 步外部命令**直接 `os.execve` 自替换（`AGENT_REBOOT_CMD` 的白名单 systemctl/docker/supervisorctl/service 全是宿主机设施，容器里 spawn 即透出沙箱，`reboot_plan` 与 `perform_reboot` 必须同一判据；容器内配了该 env 启动即打 WARNING，不静默）；备份用镜像内 PG 16 客户端。另三条硬边界：① **`data/` 只挂运行期子目录（2026-11-01 起含 `state`/`mirror`/`ssh`：收容 data/ 根单文件状态（`.env.example` 重定向注释块）、异地备份落点、known_hosts TOFU），绝不整卷挂 `/app/data`**（遮掉镜像内 `data/fonts`，文字卡片静默失败）；**web 写面容器内可用（P1-2，移植自 UGREEN 028ed19）**：compose 单文件挂载 `.env`/`config.yaml`（`deploy.py docker` 预建后者——单文件挂载要求目标存在，否则 docker 当目录创建）+ `AGENT_ENV_FILE: /app/.env` + 镜像 `chown app /app`（原子写同目录 tmp）+ entrypoint 修单文件属权（`TestWebWriteMounts` 锁接线）；② 镜像**不设 `USER app`**，由 `scripts/docker-entrypoint.sh` 在 root 下修挂载点属权再 `gosu` 降权——日志/归档/账本对不可写目录全是容错降级，不修属权表现为「日志只剩控制台、账本不动」且不报错（非 root 启动时改为自检挂载点可写性并打 ERROR）；③ PG 客户端必须从 `postgres:16-bookworm` 取（Debian 自带 15 会被服务端 16 拒；tag 不带 `-bookworm` 则 glibc 2.38 在 bookworm 上跑不了）；④ **镜像必须同时支持 amd64/arm64**：外部库一律按 multiarch tuple 用 glob 取（`/lib/*-linux-gnu/libpq.so.5*`），**禁止**写死 `/lib/x86_64-linux-gnu` 之类的具体架构——写死后另一半架构在 COPY 阶段以 `lstat …: no such file or directory` 整个构建中止，且 amd64 上永远测不出来（2026-10-27 ARM NAS 实测；`tests/test_docker_deploy.py` 静态禁写死 + `.github/workflows/docker-arm64.yml` 用 qemu 全量构建两条路守着）。构建期跑 `python -c "import bot"` 冒烟。国内网络 `docker build --network host --build-arg APT_MIRROR=mirrors.aliyun.com --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple`（docker 默认 DNS 8.8.8.8 被污染，apt 源解析到 `198.18.x.x` 假 IP；PyPI 官方源同样拉不动，`PIP_INDEX_URL` 覆盖 builder 的 pip/uv 三处下载，腾讯云可用内网源 `http://mirrors.tencentyun.com/pypi/simple`）。测试必须换 project + 端口 + 全新空库 + 独立 data 目录，详见 docs/operations.md「容器化部署」；**首启自举**走 `python scripts/deploy.py docker [--up]`（生成 `.env` 0600 + 建 `data/` 运行期子目录 + `docker compose config -q` 预检，幂等；compose **解析期**就要求 `.env` 存在，缺了连 `db` 都起不来，别让用户手动拷隐藏文件/手动 mkdir；目录清单与 compose 挂载点由 `tests/test_deploy.py::test_data_dirs_match_compose_mounts` 锁死）。**镜像发布（2026-11-01 起）**：`docker-publish.yml` 合并进 main 即构建双架构推 GHCR（`ghcr.io/<owner>/yunbot:latest` + `:sha-<短哈希>`），与 docker-arm64.yml 分工=发布/测试、共用 GHA 层缓存——NAS 等部署机可直接 `docker pull` 免本机构建（本机构建的坑：ARM qemu 慢、国内 DNS 污染、工具链）；首次发布后到 Packages 设置里确认可见性（私有需 `docker login ghcr.io`） |

---

## 5. 已踩过的坑（别重犯）

| 现象 | 根因 / 教训 |
|---|---|
| CI 红了 7 个提交才发现 | `_last_error_notify` 用 `0.0` 当"未通知过"哨兵，而 `time.monotonic()` 是**开机时长** → 刚启动时第一次告警被当成冷却期内。**"未初始化"的哨兵必须用 `None`**；告警类逻辑必须有"首次必发"用例 |
| 一批用例是"恒真断言" | 典型：`assert "某字符串" not in caplog.text`，而该字符串**全仓不存在**；`assert p["text"].strip()`（换成任意常量都通过）；只断言默认值（把参数改成忽略默认值也通过）。加固方式：断言"改坏实现后必然失败" |
| 单文件变异得出"无覆盖"的错误结论 | `permissions.is_allowed` 在单文件变异下看似没覆盖，实际由 `test_workspace_skills` 覆盖。**判定"是否有任何用例覆盖"要看全量套件**（迭代验证/日常变异用 §3 分级子集即可，两者别混） |
| `zip -T -TT` / `curl 2130706433` | 白名单式参数校验必须**穷举**（禁 `-T/--unzip-command`、带 `=` 的开关必拒；**非开关操作数**是文件名，可含 `=`；curl 把所有非选项参数都当 URL 校验），黑名单必然漏 |
| `pow(2, 999999999)` 冻结事件循环 | 纯 Python 的"静态安全计算"必须同时限制**输入规模**（指数上限、运算计数） |
| `httpx` 超时被判"未送达" | 超时/断连属于**结果不确定**：既不能重发也不能当失败降级，否则用户收到两遍 |
| asyncpg JSONB 的 `tool_calls` 变成字符串 | 出库必须反序列化（`_deserialize_tool_calls`），否则下一轮 LLM 收到 `invalid type: string` |
| 全角数字 `"１２"` 通过 `isdigit()` | 需要 ASCII 的标识（QQ 号等）必须 `text.isascii() and text.isdigit()` |
| 文档数字过期 | BACKLOG 头部的测试/行数统计必须用命令实测后写入（`pytest -q`、`wc -l`），不要手写估算 |
| 老库测不出 schema 变更（CI 全新空库 Test 全线红） | DDL 里的类型/约束错误（如 `TIMESTZ` 笔误）在本地旧库上永远不触发——`CREATE TABLE IF NOT EXISTS` 是 no-op。**动过 DDL 必须对一个全新空 scratch 库跑一遍全套件**（等价 CI 起点），教训来自 A2 的 `ba0b33f`（CI #43 红） |
| 提交后 CI format 门禁意外红 | 本地 ruff 版本漂移时，**重排结果也随版本变**（0.16.6 认可的排版 0.9.6 可能不认，反之亦然）。提交前用 `pyproject.toml` pin 的版本跑一遍 `ruff format --check` 再推 |
| CI #91：7 个用例「本地绿 CI 红」 | conftest 的 autouse 夹具「`.env` 存在就 load_dotenv」把 `DATABASE_URL` 泄漏进本地测试进程（CI 无 `.env`）——restore 门用例在 CI 先 `SystemExit(2)`；run_shell 用例则依赖仓库里恰好存在 gitignore 掉的 `data/workspace`（cwd 不存在 spawn 即炸）。**教训：测试需要的环境必须用例内显式给（monkeypatch.setenv），绝不隐式依赖本地 `.env` 或 gitignore 的运行时产物；`.env` 存在与否正是本地/CI 的真实差异** |
| `FinishedException` 被 `except Exception` 吞 | NoneBot 的流程控制异常必须在最前面 `raise` |
| 变异测试用 `git checkout --` 还原，顺手丢掉同文件未提交修改 | 对**带未提交修改**的文件做变异还原，`git checkout -- <file>` 会把未提交的工作一并回退（2026-10-11 事故：BACKLOG.md 两处新修改被抹，直到自检脚本报「缺少计数块」才发现，靠重放编辑恢复）。还原临时篡改必须用**反向编辑**（sed 逆操作/精确字符串替换），或先 stash 未提交变更再变异；只有确认纯净的文件才可用 `git checkout --` |
| 改 `.env` 后 `/reboot` 静默不生效（新加白名单的群戳一戳无响应） | `load_dotenv()` 是 override=False，注入只发生在第一次启动；`os.execv` 继承**当前** environ 自替换，旧 `.env` 值被带过重启且新进程的 load_dotenv 刷不掉。修复：`bot.py` 启动时抓出生环境快照（`agentcore/env_snapshot.py`，prime() 把「先抓快照再 load_dotenv」写死在一起），re-exec 用 `os.execve` 只带快照。**教训：注入型配置 + 继承 environ 的进程自替换是隐性组合——「重启」要等价于「全新启动」，environ 必须先回出生状态再让新进程重读文件**；另注意静默 fail-closed 的 ACL（未授权只记 DEBUG）会把「配置没生效」伪装成「功能坏了」，诊断成本极高（同日定夺：戳一戳未授权改 WARNING 留痕含会话键，不回话不变） |
| 容器化三连静默降级（2026-10-26 实测） | ① **bind mount 属主**：compose 挂载点指向不存在的目录时 docker 以 root:root 创建，容器内降权用户写不进 → 日志只剩控制台、budget 账本不动、archive 不生成，**三处全都只 WARNING/ERROR 不崩**。修法：镜像不设 `USER app`，`scripts/docker-entrypoint.sh` 在 root 下修属权再 `gosu` 降权。② **PG 客户端版本**：Debian bookworm 的 `postgresql-client` 是 PG 15，服务端是 PG 16，`pg_dump` 以 `server version mismatch` 拒绝导出并静默退 JSONL；且 `postgres:16` 无后缀 tag 是 glibc 2.38 基底，库在 bookworm 上 `GLIBC_2.38 not found`——必须用 `postgres:16-bookworm`。③ **整卷挂 `/app/data`**：遮掉镜像内 `data/fonts`，文字卡片渲染静默失败。**共同教训：容器化把「缺依赖」从「启动即炸」变成「静默降级」，验收必须逐项实测（写一次文件、跑一次备份、渲一次图），不能只看容器是 healthy** |
| 反向 WS 的 403 是空响应体 | OneBot v11 握手**先查 `X-Self-ID` header 再查 access token**，任一缺失都在 accept 前 close，uvicorn 统一呈现为 `Content-Length: 0` 的 403，**adapter 的鉴权 WARNING 只在日志里**（`Missing X-Self-ID Header`）。排障别只怀疑 token， curl 模拟握手要带齐 `X-Self-ID` + `Authorization: Bearer`。另：私聊投递用的 action 是 `send_private_msg` 而不是 `send_msg`，写协议端模拟器时漏了它会以为 bot 没回复 |
| 容器里「命令不存在」比缺命令更贵 | 容器部署下 `systemctl`/`journalctl` 要么没装、要么返回 `System has not been booted with systemd`。模型看到会**换参数重试**，一轮 tool-loop 全烧在错误上还答不到点。判定容器后要返回「这是容器、本来就没有、该看哪里」的自解释文案（`agentcore/runtime_env.py` 的 `host_only_hint`）。**判定必须走在 `shutil.which` 之前**——靠「镜像恰好没装 systemctl」挡下来时文案仍是「命令不存在」，且别人往镜像里装一个就破防；测试要 monkeypatch `which` 返回 None 才能测出顺序（返回路径时两种顺序都拒，是恒真断言，2026-10-26 实测踩过） |
| cgroup 解析漏剥 `.scope` | v2 混合形态 `/docker/<id>.scope` 若不剥后缀，`container_id()` 返回 `<id>.scope` 而真实 id 是 `<id>` → `docker_ctrl` 的「拒操作自身容器」自保护**静默失效**（原 `action_skills._self_container_id` 遗留，提取 `runtime_env` 时修掉）。**同族两个形态也必须逐个喂字符串**（`REVIEW-4d5c1b8..63f9444` M3 实测）：① `/docker/<id>` 后带嵌套子路径（`/docker/<id>/init`）时取「末段路径」会返回 `init`/`yunbot.service`；② Docker 在 cgroup v2 上默认 `cgroupns=private`，容器内 cgroup 只剩 `0::/`，两个自保护通道一起失效——后者退回 Docker 默认主机名（12 位短 id，只在已判定为容器时采信）。**这类"解析差一段/差一个后缀"的 bug 只在特定 cgroup 形态下触发，回归用例必须逐形态喂字符串** |

---

## 6. 文档地图

| 文件 | 内容 |
|---|---|
| `README.md` | **用户入口**（2026-10-16 拆分 + 正式化后 255 行）：简介/架构、环境要求、平台矩阵、快速开始、一键部署、配置速查、功能索引、运维速查、目录结构、里程碑、开发 |
| `docs/configuration.md` | 配置项详解（LLM / OneBot 反向 WS / 数据库 / 成本预算）——以 `.env.example` 为唯一事实源 |
| `docs/features-messaging.md` | 消息路由与唤醒词、防抖、群聊上下文、图片识别与引用/转发解析、长回复分层投递 |
| `docs/features-memory-and-kb.md` | 长期记忆、历史裁剪与滚动摘要、对话时间线、公共知识库（RAG）、MediaWiki 直查 |
| `docs/features-community.md` | 群发言榜与词云、群消息原文归档、定时提醒、定时内容推送 |
| `docs/features-skills.md` | 工具集（skills）、沙箱工作区、SSH 只读诊断、权限级别与管理员动作、run_shell、db_query |
| `docs/features-interaction.md` | 人格系统与成长层、点歌/放歌、Web 总览与全部设置、本机概览（戳一戳） |
| `docs/operations.md` | 日志归档、记录保全（归档 + 备份 + 恢复）、**容器化部署**、性能/内存基线 |
| `docs/deploy-nas.md` | **NAS 容器部署实操版**：operations.md「容器化部署」的 NAS 场景补充（端口规划、`deploy.py docker` 自举、绿联 Docker UI 兼容配置、反向 WS 切换、验收清单） |
| `CONTRIBUTING.md` | 开发环境、风格、PR 规范 |
| `AGENTS.md`（本文件） | 给接手者/Agent 的边界、纪律、不变量、坑 |
| `BACKLOG.md` | 还没做的事（§1–§5）+ 已实证缺陷（§6，含 §6.1 规范审查、§6.2 小项） |
| `docs/memory-and-persona.md` | **记忆与人格详解（当前状态）**：七路数据来源、system prompt 组装顺序即优先级、人格/成长层机制、作用域隔离、安全约定、配置总表（含表关系与索引） |
| `docs/memory-architecture-table.md` | 上文的**表格化速查版**：数据→存储→注入位置、表结构与索引、每轮时序、衰减、配置、不变量 |
| `docs/GENERAL-GUIDELINES.md` | 从本仓库纪律/评审规范提炼的**通用工程规范**（可迁移到其它项目；专属项映射见其 §8） |
| `review/REVIEW-*.md` | 各轮评审报告（按 commit 区间命名，问题都带复现证据） |
| `review/FIX-*.md` | 对应修复记录：改法、验证命令、剩余项 |
| `review/REVIEW-WORKFLOW.md` | 多子代理评审 → 主代理复核的流程约定 |

---

## 7. 交付前检查清单

- [ ] **提交前一次全量绿**：`.venv/bin/python -m pytest -q`（迭代中按 §3 分级表跑子集即可，这里付的那次全量就是门禁；CI 再全量兜底）
- [ ] 动过 `memory/store.py`、备份/恢复、归档 → 带 `TEST_DATABASE_URL` 再跑一遍
- [ ] 动过热路径/缓冲 → `RUN_PERF=1 ... tests/test_perf.py -q`（必要时更新 `perf/baseline.json`）
- [ ] 动过 web 页面 JS → `TestModalJs` 两用例绿（node 缺失时须在有 node 的环境补跑，JS 语法错误 pytest 抓不到）
- [ ] `ruff check` + `ruff format --check` 全绿（版本与 pin 一致）
- [ ] `pyright agentcore` 全绿（版本与 pin 一致）
- [ ] 新增/修改用例都做过"改坏实现 → 必须失败"的复核（相关文件级；横切面见 §3 的全量判定口径）
- [ ] 行为变更已同步 README / `docs/` / BACKLOG / `review/FIX-*.md` 的描述与数字
- [ ] 没有顺手重构、没有自动 commit/push
