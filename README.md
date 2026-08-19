# tg-cli

[![CI](https://github.com/learnerLj/tg-cli/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/learnerLj/tg-cli/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

`tg-cli` 使用当前 Telegram 账号同步消息到本地 SQLite，供终端和 AI Agent 统一检索。

这是 `learnerLj` 长期维护的个人 fork，不发布 PyPI 或 GitHub Release。唯一安装来源是本仓库的 `main` 分支。

## 功能

- 同步 Telegram dialogs 到本地 SQLite
- 提取普通消息与 RichMessage 正文，包括表格
- 按 chat、sender、时间和正则表达式检索
- 浏览最近消息、今日消息、活跃用户和时间线
- 导出 text、JSON 或 YAML
- 使用 `tg listen --persist` 维持近实时缓存
- 非 TTY stdout 默认输出 YAML，可用 `OUTPUT=yaml|json|rich|auto` 覆盖

结构化输出合同见 [SCHEMA.md](./SCHEMA.md)。

## 安装

需要 Python 3.10+ 和 [`uv`](https://docs.astral.sh/uv/)。

```bash
uv tool install --force git+https://github.com/learnerLj/tg-cli.git@main
```

更新时重复执行同一条命令。本地开发：

```bash
git clone git@github.com:learnerLj/tg-cli.git
cd tg-cli
uv sync --group dev
```

## 首次使用

```bash
# 首次运行会要求在终端完成 Telegram 登录
tg chats

# 核对当前账号
tg whoami --yaml

# 刷新本地缓存
tg refresh --yaml

# 读取与搜索
tg recent --hours 24 --limit 20 --yaml
tg search "Rust" --hours 48 --yaml
tg filter "招聘,remote,Web3" --hours 48 --sync-first --yaml
```

默认使用 Telegram Desktop 内置 API 凭证。也可以使用自己的应用凭证：

```bash
export TG_API_ID=12345678
export TG_API_HASH="your_api_hash_here"
```

不要在聊天、日志或仓库中发送验证码、API hash 或 session 文件。

## 同步模型

大多数查询命令只读本地 SQLite：

- `tg refresh` 刷新所有当前 dialogs
- `tg sync CHAT` 增量同步一个 chat
- `--sync-first` 在单次查询前刷新
- `tg listen --persist` 常驻监听并在断线后重连

避免高频无人值守刷新。日常按需运行 `tg refresh`，必要时使用 `--delay` 和 `--max-chats` 控制请求节奏。

## 常用命令

```bash
# Telegram 与同步
tg chats --yaml
tg whoami --yaml
tg refresh --yaml
tg sync "群名"
tg listen --persist
tg info "群名" --yaml

# 搜索与浏览
tg search "Rust|Golang" --regex --hours 72 --yaml
tg recent --chat "群名" --hours 24 --limit 20 --yaml
tg today --sync-first --yaml
tg top --hours 24 --sync-first --yaml
tg timeline --by hour --sync-first --yaml

# 导出与写操作
tg export "群名" -f yaml -o messages.yaml
tg send "群名" "Hello!"
tg edit "群名" MESSAGE_ID "新内容"
tg delete "群名" MESSAGE_ID
```

`send`、`edit`、`delete` 是账号写操作，风险高于本地查询和同步；只在明确需要时使用。

## 本地数据

默认数据位于：

```text
~/Library/Application Support/tg-cli/
```

其中 `messages.db` 是消息缓存，session 文件保存 Telegram 登录状态。不要提交、共享或随意删除这些文件。

## 开发验证

```bash
uv run ruff check .
uv run python -m pytest -q
uv build
```

## 来源

本项目 fork 自 [jackwener/tg-cli](https://github.com/jackwener/tg-cli)，保留原作者署名与 Apache-2.0 许可证。当前安装、问题跟踪和维护均以 [learnerLj/tg-cli](https://github.com/learnerLj/tg-cli) 为准。
