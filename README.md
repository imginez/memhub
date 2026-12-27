# memhub 重构版

**多个智能体，共用一套长期记忆。**

[![License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![重构版](https://img.shields.io/badge/v2-重构版-orange.svg)](#重构了什么v1--v2)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](#依赖)
[![依赖](https://img.shields.io/badge/服务端依赖-仅标准库-brightgreen.svg)](#依赖)
[![存储](https://img.shields.io/badge/存储-SQLite%20单文件-lightgrey.svg)](#它怎么存)

## 它替谁解决什么

一个智能体一套记忆，换个会话就忘；几个智能体各记各的，同一件事三份结论。

memhub 做的事只有一件：**给所有智能体一个共用的记忆库**——单进程 HTTP 服务 + 一个 SQLite 文件，每个智能体一个 token。本地不留副本，谁写进去的、什么时候有效、被谁取代，全在库里查得到。

> **这不是从零开始的新项目，是 memhub 的重构版本（v1 → v2）。** 沿用 v1 的 HTTP 路由和 SQLite 表结构（`ensure_schema()` 在旧库上自动补列、补索引、按 `fts_version` 重建 FTS），把查询谓词、检索、分类与记忆集整套重做了一遍——重构清单见[下文](#重构了什么v1--v2)。

- **一个进程、一个文件、零外部依赖。** 标准库就能跑；不配 embedding 时是纯关键词检索，配了就自动变混合检索。
- **记忆有层级、有生命周期。** 三层常驻（soul / user / rules）+ 五层检索（project / fact / lesson / topic / agent）；每条都能带有效期、取代链与来源席位。
- **任务状态不靠记忆猜。** 跨智能体任务走事件主表：负责人、交接链、revision、状态快照自动失效，历史保留可查。
- **谁都能写，规则层只有指定席位能写。** `rules` 层默认只有 `lead` 席位可改；其他越权一律 403。
- **敏感信息不进检索。** token / 密码 / 私钥走口令加密的 vault，不落任何检索结果与上下文。

它**不消耗你的模型额度**：服务端只做存储、检索、权限与状态流转，不调用任何模型；embedding 是可选的独立端点。

## 体系一览

| 部分 | 是什么 | 在哪 |
|---|---|---|
| 服务端 | HTTP API + SQLite（8 层表、events、embeddings、categories、memory_sets、vault、FTS5） | [`server/server.py`](server/server.py) |
| MCP 客户端 | stdio MCP 服务，16 个 `mem_*` 工具，启动时注入 `soul/user/rules` | [`client/memhub_mcp_server.py`](client/memhub_mcp_server.py) |
| 命令行 | stats / search / read / remember / update / inject / vault | [`client/memhub_cli.py`](client/memhub_cli.py) |
| 桥 | 把 claude-mem 本地库增量镜像进 memhub（零模型调用） | [`bridge/claude_mem_sync.py`](bridge/claude_mem_sync.py) |
| 运维 | 缺向量回填、健康周报、systemd 单元、tokens 引导 | [`server/backfill_v2.py`](server/backfill_v2.py)、[`server/health_weekly.py`](server/health_weekly.py)、[`deploy/`](deploy) |
| 写法规范 | 常驻层写什么、写多长、怎么测 | [`skills/memory-writing/SKILL.md`](skills/memory-writing/SKILL.md) |

细节：[架构说明](docs/architecture.md) · [使用规则](docs/usage-rules.md) · [部署](docs/deployment.md) · [claude-mem 桥](docs/claude-mem-bridge.md)

## 重构了什么（v1 → v2）

v1 的记忆库能存能查，但随记忆量涨上去，检索慢、历史语义含糊、分类靠关键词硬猜。v2 在同一个库、同一套路由上做了一轮重构：

**检索与性能**
- **统一 current-state 谓词**：`status='active'` + `valid_at/invalid_at/expired_at` 三个时间窗收拢到一个条件函数，所有查询共享。
- **FTS5 二元词索引**（`mem_fts`，`unicode61`）+ 标题精确命中 fast path + LIKE 兜底。
- **向量索引常驻内存**：启动时把当前模型的全部向量装进 numpy 矩阵与范数数组，查询按余弦取候选。
- **查询缓存**（`MEMHUB_SEARCH_CACHE_TTL`，默认 15s，写操作清空）+ 查询 embedding 的 LRU 缓存。
- **耗时分解**：返回 `timings`（fts / embed / vector / hydrate / rank）。
- **意图路由**（exact / history / howto / preference / quote / state）+ **RRF 融合** + **近重复折叠**。
- **`snippet` 精简返回、`cursor` 游标分页、`/v1/search/batch` 批量检索、`explain` 打分分解**。

**分类与记忆集**
- **开放类别注册表**：写入即分类、可自创；别名 `category_aliases`、合并 `/v1/categories/merge`、`provisional → promoted` 按使用次数自动升级。
- **记忆集 `memory_sets`**：带 100–300 字简介、`summary_version` 与 stale 判定；检索可先命中记忆集简介再下钻成员。

**时间语义**
- **双时间**：业务时间 `valid_at / invalid_at`，知识时点 `known_at`；支持 `as_of` 与 `known_at` 两种历史查询。
- **`mem_timeline`**：一条记忆的取代链，或某项目时间范围内的记忆。
- **`kind=status` 快照**：绑定 `event_id`，事件更新时自动 superseded，历史保留。

**运维**
- **健康报告** `GET /v1/health/report` + `health_weekly.py`：退化判据、孤儿类别、同义候选对、简介 stale 的记忆集、向量覆盖率；可选 Trilium 存档 / webhook 预警。
- **缺向量回填** `backfill_v2.py`：按 `(model, dim, doc_hash)` 判缺、断点续跑、滑窗限速、每日字符预算。
- **规则层 / supervisor 权限改为环境变量**（`MEMHUB_RULE_WRITERS` / `MEMHUB_SUPERVISOR`），不再是硬编码席位。

## 记忆分层

| 层 | 注入 | 放什么 |
|---|---|---|
| `soul` | 每会话常驻 | 关于智能体自身：身份、做派 |
| `user` | 每会话常驻 | 关于主人的稳定偏好与事实 |
| `rules` | 每会话常驻 | 行为准则；只有规则写者席位可写 |
| `project` | 检索 | 项目档案（overview/structure/decisions/quotes/ops/todo） |
| `fact` | 检索 | 一句话原子事实 |
| `lesson` | 检索 | 经验教训（被纠正带 `corrected`） |
| `topic` | 检索 | 一件事的起因→经过→结果 |
| `agent` | 检索 | 智能体档案（能力 / 自评 / 对主人的印象 / 规则） |

每条记忆带：`level`、`content`、`project`、`keywords`（8–13 个）、`importance`（0–4）五个必填，外加 `kind`、`tags`、`categories`、`memory_set`、`valid_at / invalid_at`、`supersedes`、`event_id`、`agent_id` 等可选字段。

## 快速开始

```bash
git clone <this repo> memhub && cd memhub

# 1) 生成 tokens.json（管理员口令 + 两个席位）
python3 deploy/bootstrap_tokens.py --agent lead --agent worker
#   → 输出的 mh_... token 分别写进各席位自己的凭据文件（一行一个，不要公开）

# 2) 起服务（默认 127.0.0.1:8787，库在 server/memhub.db）
python3 server/server.py

# 3) 写一条、查回来
export MEMHUB_TOKEN='mh_你的lead席位token'
python3 client/memhub_cli.py remember --level fact --content "memhub 已经跑起来了" \
    --project demo --keywords memhub,smoke,启动 --importance 2
python3 client/memhub_cli.py search "跑起来"
```

接进 MCP 客户端（Claude Code / Cursor / 任何支持 MCP 的宿主）：见 [`examples/mcp.config.json`](examples/mcp.config.json)，把 `command` 指向 `client/memhub_mcp_server.py`，`env` 里给 `MEMHUB_URL` 与 `MEMHUB_TOKEN_FILE`。

要求：Python 3.10+、SQLite 带 FTS5；可选 `numpy`（向量检索）、`openssl`（vault）。

## MCP 工具（16 个）

| 工具 | 做什么 |
|---|---|
| `mem_search` | 检索。默认只返回当前有效；`include_historical` / `as_of` / `known_at` 查历史；`mode=keyword` 纯关键词；`snippet` / `explain` / `cursor` |
| `mem_read` / `mem_project` / `mem_stats` | 读单条 / 读某项目全景 / 看各层统计 |
| `mem_inject` | 取常驻注入包：`soul` + `user` + `rules` 全量 active |
| `mem_remember` / `mem_update` | 写入 / 更新（状态、有效期、取代链、类别、记忆集） |
| `mem_events` / `mem_event_get` / `mem_event_create` / `mem_event_update` | 任务事件主表：建、读、列、更新（状态变化、交接、完成） |
| `mem_timeline` | 一条记忆的取代链，或某项目时间范围内的记忆 |
| `mem_categories` / `mem_memory_sets` | 开放类别注册表 / 记忆集列表与详情 |
| `mem_vault_put` / `mem_vault_get` | 口令加密存取隐私条目 |

## HTTP API 速查

所有 `/v1/*` 都要 `Authorization: Bearer <token>`；`/health` 免鉴权。

- **GET**：`/health`、`/v1/stats`、`/v1/read?id=`、`/v1/project?name=`、`/v1/inject`、`/v1/event?id=`、`/v1/events`、`/v1/vault/get?name=`、`/v1/categories`、`/v1/memory_sets`、`/v1/memory_set?id=`、`/v1/timeline`、`/v1/health/report`
- **POST**：`/v1/search`、`/v1/search/batch`、`/v1/search/sets`、`/v1/remember`、`/v1/update`、`/v1/event`、`/v1/event/update`、`/v1/categories/merge`、`/v1/memory_set`、`/v1/memory_set/update`、`/v1/memory_set/assign`、`/v1/vault/put`、`/v1/admin/token`（管理员口令换席位 token）

错误响应统一带 `hint`；资源被权限挡住时给出明确原因（`rules_readonly`、`event owner` 等）。

## 它怎么存

- **唯一权威库**：SQLite（WAL）。8 张层级表 + `events`（任务事件）+ `embeddings`（向量）+ `categories` / `category_aliases` / `memory_categories` + `memory_sets` / `memory_set_members` + `vault` + FTS5 虚表 `mem_fts`。
- **当前有效**：`status='active'` 且 `valid_at<=now<invalid_at`；历史可回放。
- **事实更替不覆盖**：`supersedes=[旧id]` + `valid_at`，旧条自动标失效但保留。
- **任务状态**：`events` 表唯一权威；每次更新 revision+1，相关 `kind=status` 快照自动 superseded。
- **向量可选**：`MEMHUB_EMBED_URL` 配了才走混合检索；缺向量由 `backfill_v2.py` 按预算回填。

## 部署

单机常驻用 systemd：见 [`docs/deployment.md`](docs/deployment.md) 与 [`deploy/`](deploy) 下的单元文件。要点：代码 `/opt/memhub`，数据 `/var/lib/memhub`，token `/etc/memhub/tokens.json`（0600），默认只监听 127.0.0.1，要对外走反向代理或隧道。

备份就是 `sqlite3 ... ".backup"` 一个库文件 + 保管 `tokens.json`。

## 目录

```
memhub/
├─ server/      server.py · backfill_v2.py · health_weekly.py
├─ client/      memhub_mcp_server.py · memhub_cli.py
├─ bridge/      claude_mem_sync.py
├─ deploy/      bootstrap_tokens.py · memhub*.service · memhub*.timer
├─ skills/      memory-writing/SKILL.md · scripts/mem-size.mjs
├─ docs/        architecture.md · usage-rules.md · deployment.md · claude-mem-bridge.md
├─ examples/    mcp.config.json
├─ CHANGELOG.md v1 → v2 重构记录
└─ tests/       smoke_test.py
```

## 许可

MIT，见 [LICENSE](LICENSE)。
