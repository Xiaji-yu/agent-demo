# FIX-3a3ce4a..af76a6f.md
> 项目已于 1.1.0 更名为 YunBot；下文旧路径/命令为历史证据


对应评审：[`review/REVIEW-3a3ce4a..af76a6f.md`](REVIEW-3a3ce4a..af76a6f.md)。
分支：`fix/review-3a3ce4a-af76a6f`。修复日期：2026-12-01。

## 修复总览

按“必要项先修、产品语义待拍板”执行：

- **已修**：M-H1、M1、M2、M3、M4、M5、M6、M7、M9（按拍板保持长度切分并收窄文档）、M10、M11、M12、L1–L13。
- **待真机验证**：M8 默认 OneBot 回声策略暂不改动，需先抓取真实回声的 file_id/size 字段。

## 批次一：凭据输出与恢复演练（M-H1 / M7 / L3 / L4 / L13）

- restore 超时异常不再内嵌完整 `TimeoutExpired.cmd`，避免 `PGPASSWORD` 进 stderr/cron 日志。
- `mask_url()` 同时打码 userinfo 与 query 中的 `password`/`sslpassword`。
- `_restore_sql` 的 stdout 改独立线程抽水，600s 超时覆盖 stdout 阻塞与进程退出。
- `table_counts()` 支持排除集，源库不再对 `group_messages_raw` 等排除大表做无用精确计数。
- 向量校验增加列类型维度对比，空表也能发现维度不一致；默认维度改引用运行时常量。
- 自愈链补跑 `repair_schema`；成功横幅收窄为“migrate/repair 自愈 OK”。
- 显式 `--file *.age` 在建库前拒绝；`--max-drift-pct` 要求有限非负数，`--sample` 要求正整数。
- restore 后连接/对账/自愈/清场异常统一返回 1 并打印清场指引；连接关闭互不阻断。
- 修正 capsys 二次读取、变异台账不存在用例名等测试问题。

## 批次二：人格装配与播种（M1 / M2 / L7 / L12 部分）

- `load_manager()` 与 `PersonaManager` 共用 env 优先的目录解析，`PERSONAS_DIR` 自定义目录也会播种。
- 播种 `OSError` 响亮告警后降级装配，不再拖死整个 bot。
- 播种改 0600 临时文件 + fsync + `os.replace`，消除 0644 窗口与半截目标文件。
- `TestStartupWiring` 改 AST 断言 `persona_manager` 唯一赋值来源是 `load_manager`。

## 批次三：历史时间边界（M3 / L6 / L11）

- `_stale_history_block` 过滤 `inf/nan`，异常时间戳不再崩轮。
- `summary_enabled=false` 仍通过 `get_history_window` 应用年龄边界，但不做 token 预算裁剪/摘要。
- 历史前缀 token 津贴样本补跨年年份。
- 模仿时间前缀正则要求包含 `HH:MM`，不再剥掉“消息发送于失败”等非时间括号。
- 年龄边界测试新增摘要水位断言，锁住“超龄原文确实进入滚动摘要”。

## 批次四：定时页与提醒（M4 部分 / M5 / L9 / L10）

- 取消 trusted 只恢复 `disabled`，不再把原先停用任务自动启用。
- 提醒编辑旧行取消失败时补偿停用新行；web 保存失败记录服务端日志与 `cron_web_save_failed` 审计。
- `/api/cron/run` 补两段确认，前端 confirm → preview → run。
- once 文案改“成功投递后停用（不删除）”；once/trusted 提示用列表拼接，不再短路。
- save 换值测试改 fresh nonce，真正验证 challenge 绑定；补 run HTTP 用例、6 段边界、name+file 并存回归。
- cron owner 负例从异步试跑用例中拆出。

## 批次五：沙箱、出站、测试与文档（L1 / L2 / L5 / L8 / M9 部分 / M10 / M11 / M12）

- cgtop 拒绝 `-Mhost`、`-bMhost`、`--mach=host` 等粘连/缩写形态。
- pidstat 按 arity 消费 `-U/-T/-C/-G/-p/--dec` 取值，位置参数改严格数字正则。
- 出站重打包用换行连接，保留段落/列表边界；短段上限固定 6 的文档口径统一。
- lookahead 正负例全部相对化，消除 2027 年确定性 CI 红与恒真退化。
- QQ 打码正则允许可选反引号，补投毒用例；清理新发现的明文 occurrence。
- 同步 AGENTS、`.env.example`、CHANGELOG、docs、BACKLOG 的计数、行为与遗留状态。
- CHANGELOG `[未发布]` 移到文件顶部并补录本批用户可见变更。

## 批次六：按拍板收敛产品语义（M4 / M6 / M9 / L12）

- 提醒只支持启用态：后端拒绝 `enabled=False` 与 `trusted=True`，前端切换提醒类型时强制启用并禁用权限/状态编辑。
- outbox 拆账：recent 保持 500 行有界窗口；uncertain 独立追加到 `outbox.jsonl.uncertain`，通知成功后按快照销账；旧版混在 recent 的 uncertain 自动迁移；面板改读完整 `peek_uncertain()`。
- 出厂人格删除写 `.deleted.json` tombstone，重启播种跳过；重新保存同名人格清除 tombstone。
- 长代码块按拍板保持 `SINGLE_MAX` 长度切分，文档已收窄，不实现围栏续接。

## 验证

- 相关回归：**220 passed / 1 skipped**；新增 repair 单测与 PG 向量格式用例 **2 passed**；拍板收敛后相关套件 **128 passed**。
- 变异复核：24 项关键改动临时改坏后对应用例均变红，随后还原；summary-disabled 边界、query 密码输出、outbox 拆账、tombstone 与提醒 UI 均复跑确认红。
- 默认全量：**4047 passed / 83 skipped**（97.51s，exit 0）。
- PG 全新空库全量：**4145 passed / 9 skipped**（109.64s，exit 0）。
- RUN_PERF：**9 passed**。
- `perf_baseline.py --repeat 5` 仅报 `split_message_ms` 2.07x；该函数本轮未改，独立 11 次旧/新实现中位数为 **9.165ms → 9.803ms（1.07x）**，按基线脚本噪声/观测项记录，不立回归。
- `check_review_docs.py --write-stats`：通过，计数块更新为 **106 文件 / 4130 收集（4047 通过 + 83 跳过）**。
- ruff check/format：双绿（269 文件）；pyright：0 errors；`import bot`：ok；`uv lock --check`：72 包通过。

## 遗留 / 待真机验证

- **M8 默认 OneBot 回声**：登记侧无 file_id 时仍可能吞用户首次回发文件。按拍板暂不改动，需先抓取真实协议端回声的 `file_id`/`file_size`/`name` 样本，再决定短 TTL、软拦截或精确匹配策略。
