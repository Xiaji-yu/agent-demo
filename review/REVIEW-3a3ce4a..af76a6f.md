# agent-demo 近期 Commit 评审报告
> 项目已于 1.1.0 更名为 YunBot；下文旧路径/命令为历史证据


**评审范围**：`3a3ce4a..af76a6f`（21 个 commit，41 文件，+2470/-115；上轮评审修复批 + 人格装配/短段连发 + 历史时间边界/检索归因 + 文档计数）
**评审日期**：2026-12-01
**评审方式**：5 线并行 Workflow（deepseek-flash 初审 → step-5 复核，10 agent 全部完成）+ 主代理逐条实证（默认/PG 全新空库双套件、ruff/pyright、RUN_PERF、CI API、最小复现）
**工作区状态**：审查前 `git status --short --branch` 为 `## main...origin/main`，干净；审查过程未改受版本控制文件，仅新增本报告与评审索引行。
**修订（2026-12-01）**：补充威胁模型后，原 H1 降级为 **M-H1**。编号保留以便追溯；Web 备份的 token+2FA 保护的是备份下载面，不能直接证明 CLI stderr/journal 的读取面与备份一致，但当前也没有证据证明日志会被非授权人员读取或外发，故按 M（凭据卫生/持久化泄漏风险）处理。
**修复记录**：必要项修复与待拍板项见 [`FIX-3a3ce4a..af76a6f.md`](FIX-3a3ce4a..af76a6f.md)。

---

## 0. 结论摘要

| 项 | 结论 |
|---|---|
| 最高风险 | **无 H**。最高为 **M-H1（原 H1 降档）**：恢复演练/CLI 在容器 restore 超时异常中输出完整 `docker exec -e PGPASSWORD=...`，且 `mask_url()` 不处理 URL query 密码；属凭据卫生/持久化泄漏风险，建议 P1 修 |
| 问题规模 | **H×0 / M×13 / L×13**。M 主要集中于凭据输出、人格播种、历史边界、提醒状态、cron 试跑、outbox 资源、恢复演练与默认路径回声 |
| 各主题结论 | 沙箱：pidstat `-e`/pmap rc 写面已真修，残留 cgtop 粘连/缩写与 pidstat arity；引擎：时间边界主链正确，但非有限 ts 会崩轮、关闭摘要时边界失效；适配层：人格默认路径恢复，但自定义目录/不可写目录/权限窗口仍有问题；Web：toggle/delete challenge 完整，提醒 enabled/trusted 与试跑写面未闭环；演练：目标库安全但超时/计数/维度校验不足；文档：CHANGELOG、outbox、历史/人格/YAML 多处漂移 |
| 测试数（主代理实跑） | 默认 **4020 passed / 83 skipped**；PG 全新空库 **4118 passed / 9 skipped**；ruff check + format 双绿（269 文件）；pyright 0 errors；RUN_PERF 9 passed |
| 性能基线 | `perf_baseline.py` 两轮 exit 1；`--repeat 5` 仅剩 `fs_resolve_ms` 1.50x（本范围零改动）。旧/新 `split_message` 9 次中位数 **9.296ms → 10.574ms（1.14x）**，5 轮基线 1.29x，按噪声/观测项处理，不立 M |
| CI | HEAD `af76a6f` 的 CI 与 Docker Publish 均 `success`（GitHub Actions API 实查） |
| 依赖 | `pyproject.toml`/`uv.lock`/CI 工作流零变更；`uv lock --check` 解析 72 包通过 |
| 门禁（§8.3） | **无 H，不阻断**。M-H1 建议下版前修；若后续确认日志可被非授权用户读取、采集或外发，再升 H 并阻断 |

## 1. 已实证的问题

### M-H1【已复现；原 H1 降档】恢复演练/CLI 会把数据库密码写入 stdout/stderr/cron 日志

- **位置**：`agentcore/backup/db_backup.py:1028-1029`、`:1072-1078`；`scripts/drill_restore.py:66-72`、`:241-247`；`scripts/backup_db.py:219-222`。
- **证据**（主代理调用真实 `_restore_sql`，仅用 FakeProc 让首次 `wait()` 抛 `TimeoutExpired`，无真实超时/数据库操作）：异常正文包含 `PGPASSWORD=S3cr3t!pw`，`contains_password=True`。另实跑 `mask_url("postgresql://u@h/qqagent?password=S3cr3t")` 原样返回，query 密码未打码。
- **影响**：容器 restore 路径刻意把密码放进 `docker exec -e` argv；`TimeoutExpired` 字符串包含完整 cmd，`_restore_sql` 原样拼进 `RuntimeError`，drill/CLI 原样打印。drill 文档建议挂 timer/crontab，且安全声称「密码不进 stdout（cron 日志就是泄漏面）」。日志共享/外发即凭据泄漏。
- **修复建议**：超时/异常文案不得内嵌完整 cmd；统一在输出边界脱敏 `PGPASSWORD=...`、URL userinfo 与 query 中的 `password`/`sslpassword`；补两条「异常/正常输出不含密码」回归。

### M1【已复现】`load_manager()` 既忽略 `PERSONAS_DIR`，又会把播种失败变成启动失败

- **位置**：`agentcore/personas/manager.py:104-110`、`:264-290`；`plugins/qq_agent_adapter/__init__.py:1041-1047`。
- **证据**：
  1. 临时目录实跑：设置 `PERSONAS_DIR=custom` 后，`load_manager()` 仍播种 `DEFAULT_PERSONAS_DIR`，`custom` 不存在，`pm.list()==[]`。
  2. 将默认目录指向不可写/不存在父目录，`load_manager()` 抛 `FileNotFoundError`；`_init_agent` 该段无 try，后续 engine/scheduler/sink/matcher 装配全部跳过。
- **影响**：自定义目录部署仍复现「人格全量 fallback」；不可写 bind mount/只读盘/磁盘满会把非核心人格增益变成全 bot 启动即死。
- **修复建议**：目录只解析一次（env 优先）并播种同一路径；捕获 `OSError` 后响亮告警并回退 `PersonaManager()`，不阻断装配；补自定义目录与不可写目录回归。

### M2【已复现】人格播种先以 0644 落盘，再 chmod 0600，存在本地竞态读取窗口

- **位置**：`agentcore/personas/manager.py:272-280`。
- **证据**：主代理用临时包目录 + `os.chmod` 探针实测，`shutil.copy2` 完成时目标模式为 `0o644`，随后才执行 `0o600` chmod；仓库跟踪模板本身也是 100644。
- **影响**：同机非特权用户可通过 inotify/目录轮询竞态读取播种中的人格正文；若包内存在私有人格，属本地竞态型隐私窗口。复制非原子，中断/磁盘满还可能留下半截文件并在下次因 `exists()` 跳过。
- **修复建议**：同目录 0600 临时文件 + `os.replace`，或 `os.open(..., O_CREAT|O_EXCL|O_NOFOLLOW, 0o600)` 创建后写入；补「创建即 0600」与复制中断回归。

### M3【已复现】历史时间边界有两个残余：非有限 `ts` 崩轮，关闭摘要时边界完全失效

- **位置**：`agentcore/loop/engine.py:1063-1084`、`:1374-1393`；`plugins/qq_agent_adapter/config_yaml.py:190-199`。
- **证据**：
  1. InMemory 会话写入 `ts=float("-inf")` 后，`AgentEngine.run(...)` 直接抛 `ValueError: cannot convert float NaN to integer`；PG `timestamptz` 实测允许 `-infinity/infinity`。
  2. `summary_enabled=false` 时 `_prepare_history` 走无 ts 的 `get_history`，8 天旧消息仍完整进入 prompt；schema/文档却无条件承诺 `history_max_age_hours` 生效。
- **影响**：一条异常时间戳即可让会话全部回复失败；关闭摘要后同类「旧历史被当成现在」事故会复发。
- **修复建议**：时间戳收集过滤 `math.isfinite`；年龄裁剪独立于摘要开关，或 schema/UI 明确绑定前提并灰置；补 `-inf/+inf/nan` 与 `summary_enabled=false` 回归。

### M4【已复现】提醒的 enabled/trusted 状态未端到端落地，编辑失败可双发，切换 trusted 可误启用

- **位置**：`plugins/qq_agent_adapter/cron_web.py:326-342`；`plugins/qq_agent_adapter/web.py:4543-4545`、`:5907-5929`。
- **证据**：
  1. `normalize_payload(kind="reminder", trusted=True, enabled=False)` 得到 `enabled=False/trusted=True`，真实 InMemory store 落库仍为 `enabled=True`，且无 trusted 字段。
  2. 注入 `schedule_cancel` 异常：旧 `id=1` 与新 `id=2` 同时 enabled；端点返回 409 且不记录部分成功审计，重试继续叠加。
  3. Node 仿真：停用任务 `checked=false` → 勾 trusted → 取消 trusted 后变成 `checked=true/disabled=false`。
- **影响**：预览可写「保存为停用」但提醒仍激活；编辑失败产生重复提醒与未审计副作用；仅切换权限字段即可把停用任务激活。
- **修复建议**：提醒面明确只支持启用态并拒绝不支持的组合，或真正持久化 enabled/trusted；store 提供事务化 replace/补偿；取消 trusted 只恢复 `disabled`，保留原 `checked`；补状态与故障注入回归。

### M5【已复现·读码】`/api/cron/run` 有真实执行/持久化副作用却无两段确认，提示还把「停用」说成「删除」

- **位置**：`plugins/qq_agent_adapter/web.py:5997-6008`；`agentcore/scheduler/agent_turn.py:267-288`、`:319-345`；`agentcore/scheduler/cron_admin.py:302-309`。
- **证据**：`run_agent_turn()` 创建 `runner.run_job(hit)`，会写 sidecar、调用引擎/工具并投递；once 成功后改 `jobs.json` 停用。FIX 称「run 不写数据维持现状」，与实际相反。QQ `/cron run` 的 `if delete_after_run: return` 短路 trusted 提示；文案「跑完即删除」与实际「成功才停用、从不删除」不符。
- **影响**：一次点击可触发真实 LLM/tool/投递和状态写入，属未闭环的误触面与声称失真；管理员可能误以为失败的一次性任务已删除。
- **修复建议**：给 run 补 challenge，或收窄全部代码注释/FIX/AGENTS 声称；once 改为「成功投递后停用（不删除）」，once/trusted 用列表拼接；补 run 端点 409/审计/提示用例。

### M6【已复现 + 推演】outbox uncertain 保底造成无界增长、同步 O(N²) 重写、面板盲区与文档失真

- **位置**：`agentcore/outbox.py:218-234`、`:79-80`；`plugins/qq_agent_adapter/web.py:306-317`；`docs/features-messaging.md:259-261`。
- **证据**：旧 uncertain 行被移到文件头且不计入 500 行上限；251 行实测 `recent(200)` 看不到旧 uncertain，但 `peek_uncertain()` 仍返回。强模型纯内存仿真 2000 条 uncertain 累计读取约 200 万行、重写约 188 万行。文档仍写「超 500 行保最新」。
- **影响**：协议持续超时且进程不重启时账目无界增长，每次 `record()` 在事件循环内同步全量读/超限全量重写；面板显示「无悬空」但启动通知仍拿得到账。
- **修复建议**：uncertain 账目与有界 recent 分离，或追加写 + 定期压缩/超限告警；面板改用只读 `peek_uncertain()`；同步文档并断言文件原文/面板结果。

### M7【推演为主】恢复演练的超时、源库计数与空表维度校验不足，可能挂死或误报可用

- **位置**：`agentcore/backup/db_backup.py:1068-1070`；`scripts/drill_restore.py:100-108`、`:173-206`、`:275-327`。
- **证据**：
  1. `proc.stdout.read()` 在唯一 `wait(timeout=600)` 之前，stdout 不 EOF 时永远到不了超时；外层无总 deadline。
  2. `table_counts()` 对源库所有表精确 `count(*)`，包含随后被 `compare_counts()` 丢弃的 `group_messages_raw` 等排除大表。
  3. drill 默认维度 1024，运行时默认 2048；空向量表 `vector_health` 返回空维度集合，自愈只跑 `migrate` 不跑 `repair_schema`，仍可能打印「恢复库可直接启动」。
- **影响**：定时演练可能无限挂住并残留子进程/scratch；每次演练对生产源库做无用大表扫描；旧维度空表备份可能误报通过，启动后向量写入失败。
- **修复建议**：并发抽水 + 总超时 + 杀进程组；源库计数前过滤排除表；比较源/恢复库向量列类型并补 `repair_schema` 检查，否则收窄成功横幅。

### M8【已复现】默认 OneBot base64 路径仍会吞掉用户首次回发的同名同大小文件

- **位置**：`agentcore/outbound_files.py:89-99`；`agentcore/skills/file_sender.py:308-313`；`.env.example:278-280`。
- **证据**：`note_sent_file("u1", name="报告.md", size=100)` 后，`is_recent_sent_file("u1", file_id="fid-USER", name="报告.md", size=100)` 返回 `True`。默认 `NAPCAT_HTTP_URL=` 走 OneBot base64 路径，登记侧不记 file_id。
- **影响**：默认部署下「bot 发报告 → 用户回发同名同大小文件」第一次仍被静默吞；上轮 M2 只封了「双方 id 都已知且不等」分支。
- **修复建议**：为 id-less 兜底设短 TTL/独立策略，或命中降级为可提示软拦截；补「登记无 id + 入站有 id」负例。

### M9【已复现】出站围栏保护不完整，且短段上限硬编码推翻运营阈值

- **位置**：`plugins/qq_agent_adapter/outbound.py:198-218`、`:248-293`、`:872-875`；`docs/features-messaging.md:243-244`。
- **证据**：20 行反引号代码块在默认 `SINGLE_MAX=100` 下被切成两段，第二段无开围栏；`~~~`/缩进代码块空行仍被拆。`DEFAULT_SHORT_BURST_SEGMENTS=6` 硬编码，`AGENT_REPLY_MERGE_SEGMENTS=1..5` 被 `max(...,6)` 推翻。
- **影响**：代码不可直接复制；commit/BACKLOG/文档「代码块不拦腰切断」「阈值均可用 env 覆盖」不成立。
- **修复建议**：切分器识别围栏类型/长度并补续段开围栏，或收窄文档；短段上限增加 env/schema 开关或删除「全部阈值可覆盖」声称。

### M10【已复现】CHANGELOG `[未发布]` 漏记恢复演练及后续 4 项用户可见变更

- **位置**：`CHANGELOG.md:77-99`。
- **证据**：`da5d138`（恢复演练）未入段；`a76613b` 重写后又有 `ac26c2d`（人格装配）、`180d85c`（空行语义边界/短段连发）、`845011d`（历史时间边界/检索归因）、`ff0a2d8`（回声误杀修复）四个用户可见 commit，段内仍只列此前 5 项。
- **影响**：发布说明继续不完整；上轮 M7 同型复发。
- **修复建议**：补录上述变更并移到文件顶部；发布前按 `git log <tag>..HEAD` 机械核对用户可见 commit。

### M11【已复现】lookahead 测试仍留固定未来日期，2027-10-02 起必红

- **位置**：`tests/test_nudge.py:1912`。
- **证据**：注入 `now=2027-10-02 12:00 +08:00`，`extract_events("2027年12月1号截止", now, lookahead_days=60)` 返回非空，但断言要求 `== []`。
- **影响**：未来 CI 规则性失败；红过之后负例退化为恒真。与本轮刚修的 `11月15号` 属同一时间炸弹模式。
- **修复建议**：改为相对「窗口外 N 天」日期，并补边界 ±1 天断言。

### M12【已复现】QQ 号打码守卫可被 Markdown 反引号绕过

- **位置**：`tests/test_repo_guards.py:443-446`；`BACKLOG.md:665`。
- **证据**：正则对普通 `群 <号码>` 命中，对带反引号的 ``群 `<号码>` `` 不命中；本批新增 occurrence 正是后者，`test_real_tree_has_no_real_qq_numbers` 仍绿。
- **影响**：隐私守卫的「零命中」声称失效。因同一群号已在既有跟踪文件出现，本次未新增可识别对象，故定 M 而非 H。
- **修复建议**：扫描前剥离 Markdown 标记或正则允许可选反引号；补反引号形态投毒用例并打码新增 occurrence。

### L（13 条，压缩列出）

| # | 位置 | 一句话 | 证据 |
|---|---|---|---|
| L1 | `agentcore/workspace/runner.py:771-775` | cgtop `-Mhost`/`--mach=host` 仍放行；只拒独立 `-M` 与 `--machine=` | `permitted(...,["-b","-Mhost"]) == (True,"")`；本机 `--help` 明载 `-M --machine=` |
| L2 | `agentcore/workspace/runner.py:709-743` | pidstat 白名单不消费 `-U/-T/-C/-G/-p` 的字符串操作数，合法过滤命令反被拒；空/畸形位置参数却放行 | `-C python`、`-p ALL` 被拒；`""`、`"1,"`、`"1,,2"` 放行 |
| L3 | `scripts/drill_restore.py:122-134` | `--max-drift-pct nan/inf` 可让行数漂移校验恒通过 | `compare_counts({'facts':100},{'facts':1},float('nan')) == []` |
| L4 | `scripts/drill_restore.py:252-312`、`tests/test_drill_restore.py:363/473` | scratch 连接在 try 外、通用异常无清场提示；capsys 二次读取使 stderr 断言恒空；变异台账引用不存在的用例名 | 读码 + CaptureFixture 语义复刻 |
| L5 | `AGENTS.md:150/158/165/166`、`docs/features-interaction.md:323/417/463`、`docs/memory-and-persona.md:236-248`、`BACKLOG.md:639/646` | 文档漂移：pmap 双重分组、YAML 35/29（实测 36/30）、modal 18（实际 24）、提醒旧顺序、历史旧维度、L3/L6 遗留状态矛盾 | 静态核对 + AST/文本计数 |
| L6 | `agentcore/loop/engine.py:312-314` | `_HISTORY_PREFIX_TOKENS` 仍按无年份「最长」前缀计算；跨年实际多 1 token | 常量 15，跨年样本 16 |
| L7 | `tests/test_personas.py:406-417` | 人格接线锁只做源码子串断言，注释/等价裸构造可绕过 | `persona_manager = (PersonaManager())` + 保留注释仍通过两条断言 |
| L8 | `plugins/qq_agent_adapter/outbound.py:746` | 新切分器吃掉段间空行后，重打包仍用 `"".join`，>30 段时段落/列表项粘连 | 31 段重打包到 30 段，0 换行 |
| L9 | `tests/test_web.py:4045-4060` | save 换值回归复用已消费 nonce，绑定退化仍因重放 400，无法证明「所见=所写」 | `_save()` 已消费 nonce 后再写 B |
| L10 | `tests/test_cron_web.py:111-162`、`tests/test_outbound.py:1407-1438`、`tests/test_pipeline.py:167-182` | 测试组织/边界残余：owner 负例寄生在异步用例尾部；6 段边界与 name+file 并存形态零覆盖 | 读码 + 路由/断言敏感性分析 |
| L11 | `agentcore/loop/engine.py:505-510` | 模仿时间前缀正则过宽，会剥掉非时间括号 | `（消息发送于失败，请重试）正文` → `正文` |
| L12 | `agentcore/personas/manager.py:264-290` | 播种是逐文件补缺而非「目录为空才播种」，删除出厂人格重启后复活 | 临时目录 delete → load_manager 后恢复 |
| L13 | `scripts/drill_restore.py:235-240` | 显式 `--file *.age` 会先 FORCE DROP scratch，再由 restore 拒绝 | 默认 picker 有 kind 过滤，显式 file 绕过预检 |

**L 批量关闭计划（>10 条）**：随本批必修 L1–L7、L11–L12（参数/异常/文档/接线锁/正则/播种语义）；L8–L10 随 outbound/web 测试批关闭；L13 随 drill 预检批关闭。全部建账，不得连续两轮遗留。

## 2. 被证伪的发现

1. **pidstat `-e` RCE 仍可复现**——证伪：修复后独立/组合恶意形态均被显式拒绝，完整执行面已封。
2. **pmap rc 写面仍可复现**——证伪：`-n/-N/-C/--read-rc*` 均拒。
3. **drill 可能恢复到生产库**——证伪：目标库名固定 `agent_demo_scratch`，恢复 URL 仅替换源 URL path。
4. **默认会误选加密备份**——证伪：picker `kind=="pg_dump"` + restore 二次拒绝；残余仅显式 `--file` 预检顺序（L13）。
5. **提醒编辑 add 失败仍会丢旧提醒**——证伪：先建后删已覆盖；本轮 M4 是 cancel 失败/状态持久化的新残余。
6. **toggle/delete challenge 可换值/重放**——证伪：fresh-nonce 换值用例有效；save 的测试缺口另见 L9。
7. **outbox uncertain 仍会被 MAX_LINES 蒸发**——证伪：保底算法有效；真正问题转为资源/面板/文档（M6）。
8. **`split_message` 已造成显著性能回归**——暂证伪/降级观测：基线脚本两轮报 1.11x/1.83x，同进程 9 次中位数旧/新 1.14x，5 轮基线 1.29x；`fs_resolve` 本范围零改动。
9. **人格默认路径仍全量丢失**——证伪：默认 `data/personas` 播种正常；残余为自定义目录、不可写启动失败与权限窗口（M1/M2）。
10. **并发 drill 互踩升 M**——不升级：脚本确实无互斥，但文档已要求共享实例不要自动演练并约定 scratch 独占；作为已披露取舍记录。
11. **新群号构成 H 级新泄漏**——降级 M12：同一号码已在既有跟踪文件出现，本次没有新增可识别对象；真正问题是守卫可绕过并新增明文 occurrence。

## 3. 测试与文档状况

**主代理实跑**：

- `.venv/bin/python -m pytest -q` → **4020 passed / 83 skipped**（101.89s，exit 0）
- 重建 `qqagent_test` 全新空库后 `TEST_DATABASE_URL=... .venv/bin/python -m pytest -q` → **4118 passed / 9 skipped**（116.80s，exit 0）
- `.venv/bin/python -m ruff check ...` + `ruff format --check ...` → **双绿**（269 文件）
- `.venv/bin/pyright agentcore` → **0 errors, 0 warnings**
- `RUN_PERF=1 .venv/bin/python -m pytest tests/test_perf.py -q` → **9 passed**
- `uv lock --check` → **72 packages，通过**
- `.venv/bin/python -c 'import bot'` → **ok**
- `.venv/bin/python scripts/check_review_docs.py --check-stats` → **索引/产物/文档地图/BACKLOG 计数全通过**
- GitHub Actions API：HEAD `af76a6f` 的 CI、Docker Publish 均 **success**

**性能基线观测**：两轮 `perf_baseline.py` exit 1；`--repeat 5` 后仅剩 `fs_resolve_ms` 1.50x（对应模块本范围零改动）。`split_message` 受控 A/B 1.14x、5 轮基线 1.29x，未复现显著劣化。按观测/未验证面处理，不冒充已证回归。

**文档一致性**：M10/L5 为已确认漂移；M9 的代码块/阈值声称、M5 的 run 写面声称也不成立。

**未验证面清单（§8.3）**：

- (a) 真机 QQ 协议端的 file_id/file_size 实际形态（内存仿真与单测已覆盖，但真回声 id 与上传返回值是否一致仍需抓包）；
- (b) 生产规模恢复演练（评审不连生产库，仅重建测试库）；
- (c) 真浏览器 modal 行为（`TestModalJs` 的 node DOM shim 已跑，非真实浏览器）；
- (d) `perf_baseline.py` 的机器负载噪声与 `split_message` 专属基准；
- (e) M7 的真实 Docker stdout 阻塞、空表维度与 repair_schema 端到端；
- (f) 人格播种不可写/磁盘满/复制中断的真实故障注入。

**门禁结论**：当前证据下**无 H，按 §8.3 不阻断**。M-H1 属可信运维面内的凭据卫生/持久化泄漏风险，建议下版前修；若日志读取面超出备份授权面（非授权用户、集中日志、外发共享），则升 H 并阻断。

## 4. 已验证为「无问题」的关键项

- pidstat `-e` 与 pmap rc 写面修复真实有效，负例覆盖关键形态。
- cron toggle/delete challenge 绑定 action/kind/id/value，无 challenge 与 fresh-nonce 换值攻击均 400。
- 回声过滤在「双方 file_id 均确定且不等」时放行，真回声仍命中；默认 id-less 路径残余见 M8。
- 历史年龄裁剪主路径、0 关闭、全超龄保留最新 1 条、混合窗口警示均有回归；摘要水位未跳过被裁段。
- outbox uncertain 保底算法顺序正确、无重叠；问题在资源与下游读取面（M6）。
- drill 目标库固定字面量，不存在恢复进 `DATABASE_URL` 源库的代码路径。
- 默认/PG 双套件与 CI HEAD 均绿，依赖零变化。

## 5. 与在库报告的衔接复核

| 上轮编号 | 修复状态（本轮复核） |
|---|---|
| REVIEW-e079b8d..3a3ce4a H1 pidstat | **真修**；残留为 L1/L2 同族参数面 |
| M1 pmap | **真修**；AGENTS 分组文案残留 L5 |
| M2 回声误杀 | **部分修**：HTTP 有 id 路径真修，默认 id-less 路径仍误杀 → M8 |
| M3 trusted 默认停用 | **主路径真修**；取消 trusted 反向启用停用任务 → M4 |
| M4 toggle/delete 两段确认 | **真修**；run 写面/挑战残余 → M5 |
| M5 help 分节 | **真修** |
| M6 drill 测试 CI 依赖 | **真修** |
| M7 CHANGELOG | **当时真修，后续复发** → M10 |
| M8 XM-4/5 入档 | **真修** |
| M9 提醒编辑原子化 | **部分修**：add 失败安全，cancel 失败/状态持久化仍错 → M4 |
| M10 日期敏感 flake | **当时真修，同文件另一固定日期残留** → M11 |
| L3 cron task 引用 | **真修**；提示语义/短路残余 → M5 |
| L6 outbox uncertain | **保底实现真修**；资源/面板/文档未闭环 → M6 |
| L5 存量 tool 行围栏 | **按上轮拍板显式遗留**，本轮未改 |

## 6. 修复优先级建议

1. **P1（下版前）**：M-H1 restore/URL 输出脱敏 + 密码泄漏回归；M1–M5 人格/历史/提醒/cron 状态，M7 恢复演练超时与维度校验，M8 默认路径回声，M9 出站围栏/配置，M12 隐私守卫。
2. **P2（专项批）**：M6 outbox 资源与面板、M10 CHANGELOG、M11 测试日期；L8–L10 随对应测试批关闭。
3. **P3（顺手/入档）**：L1–L7、L11–L13 按批量计划逐条关闭；所有 L 建账，不得连续遗留。
