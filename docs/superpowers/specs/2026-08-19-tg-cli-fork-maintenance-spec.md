# tg-cli 个人 fork 长期维护收敛 Spec

## 1 目标与非目标

目标是把 `learnerLj/tg-cli` 收敛为唯一可维护、可安装、可验证的个人 fork：仓库和安装入口不再指向上游发行包；只保留真实使用的 CLI；SQLite 只表达 Telegram 事实；现有消息在 schema 迁移中完整保留；本地与 fork `main` 最终运行同一份已验证代码。

非目标：

- 不发布 PyPI、GitHub Release 或其它制品。
- 不修改或删除 Telegram session、消息数据库和旧源码目录 `/Users/mike/projects/tg-cli`。
- 不修改 `jackwener/tg-cli` 上游仓库。
- 不新增后台调度、服务、配置层或第二份 Skill authority。
- 不改变 `tg` 可执行文件名、默认数据目录和现有只读查询命令。

## 2 当前状态与 Authority

- 用户在 2026-08-19 明确要求 fork、修改、测试并 push；随后要求只保留自己的 `tg`，现在授权“全面改，该删的删，该改的改”，并明确不发布。
- 本地仓库：`/Users/mike/projects/kabi-tg-cli`。
- `origin`：`git@github.com:learnerLj/tg-cli.git`；`upstream`：`git@github.com:jackwener/tg-cli.git`。
- 当前实现分支：`codex/rich-message-sync`；实现起点 `IMPLEMENTATION_BASE_SHA=f8bd892fd6cc0611b623152443bbe22a6399bd5f`。最终 review 以独立提交本 spec 的 commit 作为 `FULL_BASE_SHA`。
- fork 默认分支仍为 `main`，当前修复尚未进入 `main`。
- 当前验证基线：`137 passed`，Ruff 与 `git diff --check` 通过；BC Monitor 富文本 live 读取成功。
- 项目没有本地 `AGENTS.md` 或 `CLAUDE.md`。用户提供的根级中文、高信息密度、保护用户数据和冲突即停规则继续适用。
- 本 spec 是本任务唯一执行大纲。用户指令高于本 spec。

## 3 交付物与 Owner

| 交付物 | Owner | 消费方 |
| --- | --- | --- |
| `pyproject.toml`、`uv.lock` | fork 打包 authority | 本地 `uv`、CI、`tg --version` |
| `README.md`、`CHANGELOG.md`、`CONTRIBUTING.md`、`SCHEMA.md` | fork 使用、输出与维护 authority | 用户、后续维护 agent |
| `src/tg_cli/cli/tg.py`、`src/tg_cli/cli/main.py` | CLI public contract | 终端用户、Vault Telegram Skill |
| `src/tg_cli/client.py` | Telethon transport 与消息转换 owner | 同步和监听入口 |
| `src/tg_cli/db.py` | SQLite schema、迁移、消息与 repair 状态 owner | client、query、CLI |
| `tests/` | 行为回归 authority | 本地验证、GitHub CI |
| fork `main` | 可安装远端 authority | Git URL 安装、长期维护 |
| Vault `.agents/skills/telegram-information-retrieval/SKILL.md` | 唯一 Telegram agent Skill authority | Codex/agent；本任务不重写其只读 contract |

删除产物：

- `.github/workflows/publish.yml`
- `SKILL.md`
- `examples/tg-refresh.cron`
- `examples/systemd/tg-refresh.service`
- `examples/systemd/tg-refresh.timer`

删除原因分别是：用户明确不发布；仓库 Skill 与 Vault Skill 冲突；高频调度与 README 的账号安全口径冲突。

## 4 系统组成与数据流

### 4.1 现有 owner 与复用入口

- Click `cli` 拥有公共命令注册；保留 `refresh` 和 `whoami`，删除功能重复的 `sync-all` 和 `status`。
- `connect()` 继续拥有 Telethon 生命周期，但删除手工伪装的设备、系统和应用版本，使用 Telethon canonical defaults。
- `fetch_history()` 继续负责 `Telegram -> Message row -> MessageDB` 编排；RichMessage 提取和 repair claim 生命周期保持现有边界。
- `MessageDB` 是唯一持久化 owner。schema 迁移、消息 upsert、repair cursor 和 lease 不得由 CLI 重复实现。
- 不新增第二份状态机、缓存、重试器或数据库。

### 4.2 运行数据流

```text
tg refresh / query --sync-first
  -> connect()
  -> Telethon messages
  -> _message_to_row()
  -> MessageDB.insert_batch()
  -> SQLite messages

历史空正文 repair
  -> MessageDB.claim_empty_message_repairs()
  -> Telethon get_messages(ids)
  -> MessageDB.insert_batch()
  -> MessageDB.finish_empty_message_repair(success/failure)
```

迁移实现只在测试库中运行。真实库必须在安装新代码、执行 `uv run tg` 或让新版本 `MessageDB()` 打开它之前完成离线备份与基线采样。先确认没有 `tg listen` 或其它 writer，再使用 SQLite backup API 生成一致快照；禁止直接复制 WAL 主文件。

首次打开旧数据库时：

```text
检测 messages.platform
  -> BEGIN IMMEDIATE
  -> 验证只有 telegram 行，否则失败且不改库
  -> 重建 messages Telegram-only schema
  -> 迁移旧 cursor 为 message_repair_state，丢弃旧 claim
  -> 删除旧 repair 表
  -> COMMIT
```

真实库备份写为同目录 `messages.db.backup-YYYYMMDD-HHMMSS`，对备份执行 `PRAGMA integrity_check`。迁移前后对按 `id` 排序的全部 canonical message 字段生成确定性 SHA-256，并比较行数、最小/最大 ID、`sqlite_sequence`、索引和 repair cursor。任何差异均停止安装和 push。备份不进入 Git。

## 5 关键数据结构与 SSOT

### 5.1 `messages`

Owner：`MessageDB`。合法 writer：`insert_message()`、`insert_batch()` 和 schema migration。

```sql
CREATE TABLE messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id     INTEGER NOT NULL,
    chat_name   TEXT,
    msg_id      INTEGER NOT NULL,
    sender_id   INTEGER,
    sender_name TEXT,
    content     TEXT,
    timestamp   TEXT NOT NULL,
    UNIQUE(chat_id, msg_id)
)
```

不变量：仓库只存 Telegram；`(chat_id, msg_id)` 是唯一身份；非空正文不得被空正文覆盖；旧 `platform` 和始终为空的 `raw_json` 不再进入 public row。

### 5.2 `message_repair_state`

Owner：`MessageDB`。每个 `chat_id` 最多一行。

```sql
CREATE TABLE message_repair_state (
    chat_id       INTEGER PRIMARY KEY,
    before_msg_id INTEGER,
    claim_token   TEXT,
    lease_until   REAL
)
```

不变量：

- `claim_token` 与 `lease_until` 同时为空或同时非空。
- 活跃 lease 存在时第二个连接不能领取同一页。
- 成功完成才推进 `before_msg_id`；失败只释放 claim。
- lease 过期后可重领同一页。
- stale token 不能推进 cursor 或释放新 claim。

### 5.3 `MessageRepairClaim`

所属：`src/tg_cli/db.py`，进程内不可变值对象。

```python
@dataclass(frozen=True)
class MessageRepairClaim:
    chat_id: int
    token: str
    message_ids: tuple[int, ...]
```

构造方：`claim_empty_message_repairs()`；消费方：`fetch_history()` 和 `finish_empty_message_repair()`。它只引用数据库 state，不拥有 cursor。

### 5.4 转换与重复表示

| Source | Target | Owner | 语义变化 |
| --- | --- | --- | --- |
| Telethon `Message`/`RichMessage` | message row dict | `client.py::_message_to_row` | 提取 sender、时间和纯文本；不保存 Telethon raw object |
| 旧 messages row | 新 messages row | `MessageDB` migration | 按原 `id` 完整复制 canonical 字段；删除常量 `platform=telegram` 与未使用 `raw_json`；sequence 设为原值且不得小于最大 ID |
| 旧 cursor rows | `message_repair_state` | `MessageDB` migration | `platform=telegram` 的 `chat_id/before_msg_id` 原值写入；每个 chat 一行 |
| 旧 claim rows | 不迁移 | `MessageDB` migration | 迁移要求 writer 已停止，旧 claim 一律视为失效；下次从保留的 cursor 重领，避免继承无 owner 的 lease |

迁移 variant 与 fail-closed 条件：

- `messages` 列集合必须精确匹配已声明旧 schema 或新 schema；未知 variant 停止。
- 旧 messages 存在 `platform != 'telegram'` 或非空 `raw_json` 时停止，事务不得改库。
- 旧 cursor/claim 表若存在非 Telegram 行、未知列或重复 identity 时停止。
- cursor-only 按 cursor 迁移；claim-only 不生成空 state；两者并存时只保留 cursor；过期与未过期 claim 同样丢弃。
- 迁移保留所有 message `id`，重建三个既有索引，设置并验证 `sqlite_sequence`；事务提交后删除旧表。
- 已是新 schema 时不重建，初始化必须幂等。

## 6 接口与兼容 Contract

- 删除 public 命令：`tg sync-all`、`tg status`。对应 canonical 命令为 `tg refresh`、`tg whoami`。
- 保留 `tg` executable 和其余参数、JSON/YAML envelope。
- `MessageDB.insert_message()`、`insert_batch()` 删除 `platform` 和 `raw_json` 参数。
- `take_empty_message_repair_ids()` 重命名为 `claim_empty_message_repairs()`，返回 `MessageRepairClaim | None`。
- 旧 SQLite 数据自动迁移；发现非 Telegram 行时 fail closed，不删除任何行。
- 版本改为 `0.6.0+learnerlj.1`；包名暂保留 `kabi-tg-cli`，因为不发布，只通过 fork/local source 安装。
- README 对外唯一安装入口为 `learnerLj/tg-cli` 的 `main` Git URL；本机最终安装唯一使用干净、已提交且与 fork `main` 同 SHA 的 `/Users/mike/projects/kabi-tg-cli`。
- 发布 workflow 删除；CI workflow保留，并在 fork `main` push 后运行。

## 7 执行 Slice

### [x] S1 Fork authority 与删除范围收敛

- **结果**：仓库只指向 fork，不含发布入口、旧 Skill 或高频调度。
- **依赖**：无。
- **工作范围**：`pyproject.toml`、`uv.lock`、README、CHANGELOG、CONTRIBUTING、SCHEMA、`.github/`、`SKILL.md`、`examples/`。
- **输入与 Authority**：用户不发布及只维护自己版本的指令；C-AUTH-01、C-AUTH-02。
- **交付物**：更新的元数据、输出 contract 与文档；声明的五个文件删除；CI 增加手动触发入口。
- **验收标准**：C-AUTH-01、C-AUTH-02。
- **审查门槛**：最终集成 review 统一审查。

### [x] S2 CLI 与 transport 直接路径收敛

- **结果**：只有 `refresh`、`whoami` canonical 命令；Telethon 使用默认客户端信息。
- **依赖**：S1。
- **工作范围**：`src/tg_cli/cli/tg.py`、`src/tg_cli/client.py`、CLI/client tests。
- **输入与 Authority**：第 6 节 public contract。
- **交付物**：删除重复命令和硬编码 fingerprint；兼容提示通过 Click unknown-command 提供。
- **验收标准**：C-CLI-01、C-CLIENT-01。
- **审查门槛**：最终集成 review 统一审查。

### [x] S3 Telegram-only SQLite 与安全迁移

- **结果**：新旧数据库都由单一 Telegram schema 正常读取；repair lifecycle 保持并发与失败安全。
- **依赖**：S2。
- **工作范围**：`src/tg_cli/db.py`、`src/tg_cli/client.py`、DB/client tests。
- **输入与 Authority**：第 5 节数据结构和第 6 节兼容 contract。
- **交付物**：schema migration、单表 repair state、精简接口和边界测试。
- **验收标准**：C-DB-01、C-REPAIR-01、C-REPAIR-02。
- **审查门槛**：独立最终代码 review，subject 为 `FULL_BASE_SHA..HEAD/working tree`。

### [x] S4 本地、真实数据与 fork main 验收

- **结果**：完整验证通过；真实数据库先备份后迁移；唯一已安装 `tg` 来自本 fork 的精确 main SHA；fork `main` 与本地 SHA 一致且 CI 通过。
- **依赖**：S3。
- **工作范围**：测试、安装环境、真实 SQLite、Git origin main、GitHub Actions。
- **输入与 Authority**：C-FINAL-01、C-FINAL-02。
- **交付物**：验证证据、备份路径、commit、非 force push、CI run URL。
- **验收标准**：C-FINAL-01、C-FINAL-02。
- **审查门槛**：S3 final code review 已 closure。

## 8 验证合同

### C-AUTH-01 Fork 是唯一安装与仓库 authority

- **Oracle**：对 `rg --files` 返回的现存 authority 文件运行 `rg -n 'jackwener|pypi|uv tool (install|upgrade) kabi-tg-cli'`；单独执行 `test ! -e SKILL.md`、`test ! -e .github/workflows/publish.yml` 和 examples 删除检查；检查项目 URL、版本和安装命令。
- **通过条件**：没有旧安装/发布 authority；`jackwener` 只允许出现在 `pyproject.toml` 原作者署名、CHANGELOG 历史或 README 明确 attribution/upstream 说明中。
- **完成证据**：2026-08-19，authority `rg` 只剩原作者署名、历史和明确 upstream attribution；版本为 `0.6.0+learnerlj.1`，安装命令只指向 `learnerLj/tg-cli@main`。
- **覆盖边界**：不修改 OpenCLI 内置 catalog。

### C-AUTH-02 删除范围准确

- **Oracle**：`git diff --name-status "$FULL_BASE_SHA"` 与 `rg --files`。
- **通过条件**：只删除第 3 节列出的文件；Telegram 数据、session、旧源码目录未删除。
- **完成证据**：2026-08-19，`git diff --name-status 432a4c5` 只删除声明的五个文件；真实数据库、session 和旧源码目录仍存在。
- **覆盖边界**：不证明外部备份系统状态。

### C-CLI-01 公共命令只保留 canonical 入口

- **Oracle**：聚焦 Click tests；`tg --help`；`tg sync-all` 与 `tg status` unknown-command 测试；检查 `SCHEMA.md` 不再声明已删除命令。
- **通过条件**：`refresh`、`whoami` 可用；两条重复命令不可用；其它命令列表不回归。
- **完成证据**：2026-08-19，`uv run tg --help` 只列 canonical 命令；`status`、`sync-all` 均返回 Click exit 2；聚焦测试通过。
- **覆盖边界**：删除命令是有意 breaking change。

### C-CLIENT-01 Telethon 使用 canonical defaults

- **Oracle**：fake `TelegramClient` 构造测试。
- **通过条件**：只传 session、api_id、api_hash；不传设备、系统、app 和语言 override。
- **完成证据**：2026-08-19，constructor contract test 确认 `TelegramClient` 只收到 session、api_id、api_hash。
- **覆盖边界**：不证明 Telegram 对默认 fingerprint 的风控结果。

### C-DB-01 旧数据无损迁移为 Telegram-only schema

- **Oracle**：临时 SQLite migration tests，覆盖旧 messages、cursor-only、claim-only、cursor+claim、未知 schema、非空 raw、非 Telegram fail-closed、ID/sequence/index 保留、重复初始化和空正文升级。
- **通过条件**：Telegram 行数、ID、canonical 字段、sequence 与 cursor 保持；旧 claim 丢弃；新 schema 无 `platform/raw_json`；不支持的旧状态导致事务回滚且旧表完整。
- **完成证据**：2026-08-19，migration tests 覆盖新旧 schema、cursor/claim variants、未知列、非 Telegram、raw_json、ID/sequence/index 与 rollback；真实迁移前后 canonical SHA-256 均为 `06c8b5b4f81991e2877c8b7c4516fecac2bfeab312b333abfb7ada3abb75a5ca`。
- **覆盖边界**：测试库不等于真实库；真实库另由 C-FINAL-01 验收。

### C-REPAIR-01 claim 并发与失败语义保持

- **Oracle**：`tests/test_db.py::TestEmptyMessageRepairCursor` 与 client repair tests。
- **通过条件**：活跃 claim 不重复领取；成功推进；FloodWait/transport failure 重领同页；新消息计数不受 repair 影响。
- **完成证据**：2026-08-19，双连接 claim、成功推进、FloodWait、transport failure 与真实 SQLite abort-trigger 回归测试通过。
- **覆盖边界**：不模拟跨主机共享 SQLite。

### C-REPAIR-02 lease 过期与 stale token 安全

- **Oracle**：受控时钟的 lease expiry test 和 stale success/failure completion test。
- **通过条件**：过期页可重领；旧 token 的 success/failure 均不能改变新 claim 或 cursor。
- **完成证据**：2026-08-19，受控时钟 lease expiry 和 stale success/failure token 测试通过。
- **覆盖边界**：不验证操作系统时钟大幅回拨。

### C-FINAL-01 本地与真实数据验收

- **Oracle**：在任何新代码打开真实库前确认无 writer，使用 SQLite backup API 备份并对 source/backup 做 `integrity_check`；记录迁移前后全 canonical row SHA-256、计数、ID、sequence、索引和 cursor；运行 `uv run pytest`、Ruff、`git diff --check`、构建检查和 `tg recent --chat "bc monitor" ...`；联合检查 `type -a tg`、`uv tool list --show-paths`、可执行 symlink、`direct_url.json`、module path、版本、本地 clean SHA 与远端 main SHA。
- **通过条件**：备份先于迁移且一致；所有检查退出 0；真实 canonical 摘要与结构状态符合迁移映射；BC Monitor 最新富文本正文非空；PATH 只有一个 `tg`，安装来源为 clean local clone，版本 `0.6.0+learnerlj.1`，本地与 fork main SHA 相同。
- **完成证据**：2026-08-19，备份 `/Users/mike/Library/Application Support/tg-cli/messages.db.backup-20260819-234606` 先于迁移生成；source/backup `integrity_check=ok`，迁移前后 35,677 行、ID `1..36411`、sequence `37111` 与 canonical SHA 一致；`bc monitor` live refresh 后最新 msg `57457` 正文可读。PATH 只有 `/Users/mike/.local/bin/tg`，唯一 uv tool 版本为 `0.6.0+learnerlj.1`，`direct_url.json` 指向 clean 的 `/Users/mike/projects/kabi-tg-cli`，安装时本地与远端 main 均为 `b0a8b1be367ea3ef490074161817c8afaf279518`。
- **覆盖边界**：live 验收只覆盖当前账号可访问聊天。

### C-FINAL-02 fork main 与 CI 验收

- **Oracle**：push 前检查 Actions permission 和远端 `ci.yml`；CI workflow 增加 `workflow_dispatch`。非 force push 后核对本地 SHA 与 `git ls-remote origin refs/heads/main`；若 workflow 未注册则显式 enable；对该 SHA 触发或等待 `ci.yml`，按 `headSha`、event 和 workflow name 精确选择 run 并等待完成。
- **通过条件**：非 force fast-forward 后 SHA 一致；唯一用于验收的 run 的 `headSha` 等于目标 SHA，event 为该次 `push` 或 `workflow_dispatch`，所有 Python matrix 与 build jobs 成功，并记录 run URL。旧 run 不得作为证据。
- **完成证据**：2026-08-19，普通 fast-forward push 将 fork main 从 `b54a14d` 更新到 `b0a8b1be367ea3ef490074161817c8afaf279518`；首次注册 workflow 后对同一 SHA 触发 `workflow_dispatch`，Python 3.10/3.12/3.14 与 build jobs 全部成功，run：`https://github.com/learnerLj/tg-cli/actions/runs/32272275358`。
- **覆盖边界**：不发布制品，不修改 upstream。

## 9 迁移、回滚与受保护状态

- 数据迁移在单个 SQLite transaction 内完成；任何验证或 SQL 错误均 rollback。
- 真实库迁移前停止 writer，并通过 SQLite backup API 生成 `messages.db.backup-YYYYMMDD-HHMMSS`；source 与 backup 均须 `integrity_check=ok`，保留原 session 文件。
- 本地代码可切回任务前 commit；远端回滚只允许创建 revert commit，禁止 reset/force push。旧代码需要旧 schema 时，由用户明确决定是否从备份恢复；程序不得自动覆盖新库。
- Git push 只允许 fast-forward 到 `origin/main`，禁止 force push。
- 发现用户工作树出现来源不明修改、真实库包含非 Telegram 行、两份 authority 冲突或迁移前后计数不一致时立即停止。

## 10 修订条件

以下事实出现时必须暂停并修订本 spec：

- 用户决定发布 PyPI 或保留仓库内 Skill。
- 真实数据库包含非 Telegram 行。
- 删除 `status/sync-all` 有未发现的外部消费者。
- SQLite 旧 schema 与当前定义不符，不能由声明迁移覆盖。
- fork main 无法 fast-forward，或新增 `workflow_dispatch` 后 GitHub CI 仍不可注册/触发。

## 11 最终验收

完成前必须：

1. 所有 slice 的 criterion 有新鲜、可定位证据并标记 accepted。
2. 最终只读代码 review 没有未关闭的 Critical/Important finding。
3. 工作树和完整 diff 与本 spec 删除范围一致。
4. 本地、真实 Telegram、安装 provenance、远端 main 和 CI 均通过。
5. 明确报告删除文件、数据库备份、commit SHA、CI 结果和仍存在的风险。
