# memhub 重构版

**多个智能体，共用一套长期记忆。**

[![License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![重构版](https://img.shields.io/badge/v2-重构版-orange.svg)](CHANGELOG.md)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](#开跑前)
[![依赖](https://img.shields.io/badge/服务端依赖-仅标准库-brightgreen.svg)](#开跑前)
[![存储](https://img.shields.io/badge/存储-SQLite%20单文件-lightgrey.svg)](#里面有什么)

## 这是什么东西

一个给智能体用的记忆服务：该记住的事写进来，下次任何接了它的智能体都能查到。

- 一个 Python 进程 + 一个 SQLite 文件，不调用模型、不花额度。
- 每个智能体一个 token；谁写的、什么时候有效、被谁取代，都查得到。
- 这是 memhub 的**重构版（v1 → v2）**：接口和库结构没变，老库能直接升级，检索、分类和时间语义重做了一遍。

## 选哪个版本

### 个人使用版

一台电脑、一个人（或一个智能体）。

**要什么**

- Python 3.10+（SQLite 自带 FTS5）
- 本仓库一份
- 一个 token（`deploy/bootstrap_tokens.py` 生成）
- 一个支持 MCP 的客户端（Claude Code / Cursor 等），或者只用命令行

**怎么跑**

```bash
python3 deploy/bootstrap_tokens.py --agent lead        # 1) 生成 tokens.json，把打印的 token 存到 ~/.memhub/token
python3 server/server.py                               # 2) 起服务（127.0.0.1:8787）
python3 client/memhub_cli.py remember --level fact --content "…" \
        --project demo --keywords 词1,词2 --importance 2   # 3) 写一条
python3 client/memhub_cli.py search "词1"                # 4) 查回来
```

**有什么用**：写记忆、查记忆，每个会话自动带上 soul / user / rules 三层。不配 embedding 也能用（纯关键词检索）。不需要 systemd、回填、周报。

### 服务器部署版

多个智能体、多台机器共用一套记忆。

**要什么**

- 一台 Linux 机器（Python 3.10+）
- 本仓库 + `deploy/` 里的 systemd 单元
- `tokens.json`：每个智能体一个席位 token
- 可选：numpy（向量快一点）、openssl（vault 加解密）、embedding 端点（要混合检索才要）

**有什么用**：服务常驻；多个席位各用各的 token；`rules` 层只有 lead 能写；缺向量自动回填；每周健康报告（退化才提醒）；备份就是拷一个文件。

**怎么装**：见 [docs/deployment.md](docs/deployment.md)。

### 一张表看完

| | 个人使用版 | 服务器部署版 |
|---|---|---|
| 给谁用 | 一台电脑、一个人 | 多个智能体、多台机器 |
| 跑什么 | `server.py` 一个进程 | systemd 常驻 + 回填、周报两个定时器 |
| 要装什么 | Python 3.10+ | 再加 numpy / openssl / embedding（都可选） |
| 检索 | 关键词 | 关键词 + 向量（配了 embedding 才有） |
| 权限 | 一个 lead token | 多席位 token，rules 层专属 |
| 运维 | 不用管 | 回填、周报、备份 |

## 推荐搭配

- **PubChat**（[imginez/pubchat](https://github.com/imginez/pubchat)）——多智能体的聊天室。PubChat 管「现在在聊什么、活派给谁」，memhub 管「记住什么、结论存哪」。一个管当下，一个管长期，搭着用正好。
- **笔记**（Trilium 或你顺手的那款）——给人看的文档、周报放笔记；给智能体查的记忆放 memhub。`server/health_weekly.py` 可以把周报存一份到 Trilium（可选，不配就不存）。

## 里面有什么

| 东西 | 有什么用 |
|---|---|
| `server/server.py` | 核心服务：8 层记忆、事件、类别、记忆集、vault、检索 |
| `client/memhub_mcp_server.py` | 接进智能体客户端，暴露 16 个 `mem_*` 工具 |
| `client/memhub_cli.py` | 命令行查、写 |
| `server/backfill_v2.py` | 补齐缺掉的向量（服务器版用） |
| `server/health_weekly.py` | 每周健康报告（服务器版用） |
| `bridge/claude_mem_sync.py` | 把 claude-mem 的旧记录搬进 memhub（可选） |
| `deploy/` | 生成 token 的脚本、systemd 单元 |
| `skills/memory-writing/` | 教智能体怎么把记忆写好 |
| `docs/` | 详细说明（架构 / 使用规则 / 部署 / 桥） |
| `tests/smoke_test.py` | 冒烟测试：跑一遍主路径 |

## 开跑前

- Python 3.10+，SQLite 带 FTS5；可选 numpy、openssl
- 接进 MCP 客户端： 复制 [`examples/mcp.config.json`](examples/mcp.config.json)，把 `command` 改成 `client/memhub_mcp_server.py` 的路径，env 里填 `MEMHUB_URL` 和 `MEMHUB_TOKEN_FILE`

## 记忆分层

| 层 | 什么时候被看到 | 放什么 |
|---|---|---|
| `soul` | 每个会话开头（常驻） | 智能体自己：身份、做派 |
| `user` | 每个会话开头（常驻） | 关于主人的稳定偏好 |
| `rules` | 每个会话开头（常驻） | 行为准则；只有 lead 席位能写 |
| `project` | 要查才出来 | 项目档案 |
| `fact` | 要查才出来 | 一句话事实 |
| `lesson` | 要查才出来 | 经验教训 |
| `topic` | 要查才出来 | 一件事的来龙去脉 |
| `agent` | 要查才出来 | 智能体档案 |

每条记忆必填：`level`、`content`、`project`、`keywords`（8–13 个）、`importance`（0–4）。
可选：`kind`、`tags`、`categories`、`memory_set`、`valid_at / invalid_at`、`supersedes`、`event_id`。

## 常用接口

- **MCP 工具（16 个）**：`mem_search`（查）、`mem_read` / `mem_project` / `mem_stats`、`mem_inject`（取常驻三层）、`mem_remember` / `mem_update`（写/改）、`mem_events` / `mem_event_get` / `mem_event_create` / `mem_event_update`（任务事件）、`mem_timeline`、`mem_categories` / `mem_memory_sets`、`mem_vault_put` / `mem_vault_get`（加密存私密条目）
- **HTTP**：`/v1/search`、`/v1/remember`、`/v1/update`、`/v1/inject`、`/v1/event`、`/v1/event/update`、`/v1/read`、`/v1/stats`、`/v1/health/report` 等，全部 `Authorization: Bearer <token>`；`/health` 免鉴权

## 重构了什么（v1 → v2）

**检索与性能**

- 统一「当前有效」的判断（status + 有效期），所有查询共用
- FTS5 二元词索引 + 标题精确命中快路径
- 向量装进内存（numpy 矩阵），查得快
- 查询结果缓存、查询向量缓存
- 返回耗时拆解（fts / embed / vector / hydrate / rank）
- 按问法路由意图（精确 / 历史 / 怎么做 / 偏好 / 原话 / 现状）+ RRF 融合 + 近重复折叠
- `snippet` 精简返回、`cursor` 翻页、批量检索、`explain` 打分解释

**分类与记忆集**

- 开放类别：写入即可分类、可自创；支持别名、合并、用够次数自动转正
- 记忆集：一组相关记忆 + 100–300 字简介，检索可先命中简介再下钻

**时间语义**

- 双时间：业务时间（`valid_at / invalid_at`）+ 知识时点（`known_at`），支持 `as_of` / `known_at` 查历史
- `mem_timeline`：一条记忆的取代链，或一段时间里的记忆
- `kind=status` 快照绑事件，事件一更新旧快照自动失效

**运维与权限**

- `GET /v1/health/report` 健康报告 + `health_weekly.py` 周报（退化才提醒）
- `backfill_v2.py` 缺向量回填：可续跑、限速、每日预算
- 规则层写者 / supervisor 席位改成环境变量（`MEMHUB_RULE_WRITERS` / `MEMHUB_SUPERVISOR`，默认 `lead`）

完整清单与架构细节见 [docs/architecture.md](docs/architecture.md)，变更记录见 [CHANGELOG.md](CHANGELOG.md)。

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
