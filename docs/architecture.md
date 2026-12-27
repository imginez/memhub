# memhub 重构版（v2）架构说明

> 本仓库是 memhub 的**重构版本**：沿用 v1 的 HTTP 路由与 SQLite 表结构，不是另起炉灶的新项目。旧库可直接升级——`ensure_schema()` 自动补列、补索引，`fts_version` 变化时重建 FTS；v1 → v2 的改动清单见文末第 7 节。

## 1. 一句话

一个单进程 HTTP 服务 + 一个 SQLite 文件 + 每个智能体一个 Bearer token：把所有智能体的长期记忆收进**唯一权威库**，本地不留记忆副本。

```
  智能体 A ── MCP(stdio) ─┐
  智能体 B ── MCP(stdio) ─┤            ┌──────────────────────────────────────┐
  智能体 C ── CLI ────────┼── HTTP ───▶│ server.py  (127.0.0.1:8787)          │
  运维脚本 ── HTTP ───────┘  Bearer    │  ├─ SQLite: 8 张层级表 + events       │
                                       │  ├─ FTS5 二元词索引 + numpy 向量矩阵  │
  claude-mem 本地库 ── bridge ────────▶│  ├─ 开放类别 / 记忆集 / vault          │
                                       │  └─ 可选 embedding endpoint（混合检索）│
                                       └──────────────────────────────────────┘
```

组件：

| 目录 | 文件 | 职责 |
|---|---|---|
| `server/` | `server.py` | 全部 HTTP API、SQLite schema、检索、事件、类别、记忆集、vault、健康报告 |
| `client/` | `memhub_mcp_server.py` | MCP stdio 服务端：把 HTTP API 包成 16 个 `mem_*` 工具，并在 `initialize` 时注入 `soul/user/rules` |
| `client/` | `memhub_cli.py` | 命令行客户端（stats / search / read / remember / update / inject / vault） |
| `bridge/` | `claude_mem_sync.py` | 把 claude-mem 的本地 observations / session_summaries 增量镜像进 memhub（零 token 桥） |
| `server/` | `backfill_v2.py` | 缺向量的记忆分批回填：可续跑、每分钟节流、每日字符预算 |
| `server/` | `health_weekly.py` | 周健康报告：退化判据、可选 Trilium 存档、可选 webhook 预警 |
| `deploy/` | `bootstrap_tokens.py` + systemd 单元 | 首次生成 `tokens.json`、常驻与定时器 |
| `skills/` | `memory-writing/` | 常驻层写法的规范与体量脚本 |

## 2. 数据模型

### 2.1 八张记忆层表

每一层一张同名表：`soul` / `user` / `project` / `fact` / `lesson` / `topic` / `rules` / `agent`。

| 层 | 注入方式 | 放什么 |
|---|---|---|
| `soul` | 每会话常驻（`/v1/inject`） | 关于智能体自身：身份、做派 |
| `user` | 每会话常驻 | 关于主人的稳定偏好与事实 |
| `rules` | 每会话常驻 | 行为准则 / 设计原则；只有规则写者席位可写 |
| `project` | 检索 | 项目档案，`subcategory` 取 `overview/structure/decisions/quotes/ops/todo` |
| `fact` | 检索 | 一句话原子事实（≤60 字），一条一个事实 |
| `lesson` | 检索 | 经验教训；被纠正时带 `corrected=true` |
| `topic` | 检索 | 一件事情的起因→经过→结果，`goal` 写目标句 |
| `agent` | 检索 | 智能体档案：`subcategory=capability/self_impression/user_impression/rules`，`subject` 指档案主体 |

通用字段（每条记忆都有）：

- `id`（`m` + hex）、`title`、`content`、`importance`（0–4）、`keywords`（JSON 数组，建议 8–13 个）、`status`（`active` / `stale` / `archived` / `superseded`）
- `source_session`、`agent_id`（产生者席位，检索时可按 `agent` 过滤，`*` 看全部）
- `kind`：`fact/event/decision/preference/lesson/rule/observation/task/status/note/profile`
- `tags`（数组）、`categories`（数组）、`memory_set`（主记忆集 id）、`memory_sets`（相关集 id 数组）
- 有效期三件套：`valid_at` / `invalid_at` / `expired_at`（毫秒；`NULL` 表示无界）
- `known_at`（知识时点：该条何时被写入/被知道）
- 取代链：`supersedes`（JSON 数组）、`superseded_by`、`editHistory_infoFrom`
- 事件关联：`event_id`、`event_revision`
- 统计：`hit_count`、`last_accessed_at`、`created_at`、`updated_at`

层级专属：`project` 的 `subcategory`、`lesson` 的 `corrected`、`topic` 的 `goal`、`agent` 的 `subject` / `shared_with`。

### 2.2 当前有效谓词（current-state）

「默认只返回当前有效」的统一含义：

```
status = 'active'
AND (valid_at   IS NULL OR valid_at   <= now)
AND (invalid_at IS NULL OR invalid_at >  now)
AND (expired_at IS NULL OR expired_at >  now)
```

- `include_historical=true`：不受 status 与有效期限制。
- `as_of=<ISO8601 或毫秒>`：按业务时间回到那一刻有效的条目。
- `known_at=<ISO8601 或毫秒>`：只返回那一刻「已经知道」的条目（只比较 `known_at`）。
- 查询里出现「以前/之前/历史/原来/过去/当时」等词时，意图路由会自动切到 `include_historical=true`。

### 2.3 事件主表 `events`（跨智能体任务状态的唯一权威源）

```
event_id, project, title, status, current_owner, revision, handoff_chain,
evidence, kind, tags, created_by, created_at, updated_at, closed_at
```

- `status`：`open / in_progress / blocked / handoff / done / cancelled`
- `mem_event_update`：每次 `revision+1`，并把该事件下所有 active 的 `kind=status` 记忆自动标 `superseded`（历史保留可查）。
- `handoff_to`：写入 `handoff_chain` 并转移 `current_owner`。
- 写 `kind=status` 的快照记忆必须带 `event_id`；只有事件当前负责人或 supervisor 席位可写。
- 只有 supervisor 席位可以替别人建事件 / 改别人的事件。

### 2.4 开放类别注册表

- `categories`：`name`（唯一）、`parent`、`description`、`status`（`provisional` → 被用够次数后 `promoted`；`merged`）、`usage_count`。
- 写入时带 `categories: ["学业/期末考试"]` 即自动建类别（无需审批）；支持别名 `category_aliases`、合并 `POST /v1/categories/merge`（仅 supervisor）。
- 使用次数达到 `MEMHUB_CATEGORY_PROMOTE_USES`（默认 3）后自动升级为正式类别。
- `health_report` 会给出孤儿类别、同义候选对（基于名称相似度与层级关系）供合并。

### 2.5 记忆集（memory sets）

- 一张 `memory_sets`（`id, name, summary, summary_version, status, ...`）+ 成员表 `memory_set_members`（`role=primary|related`）。
- 写入时 `memory_set` 可以给已有集 id/名称，也可以给 `{name, summary(100–300 字)}` 现场建集；`summary_version` 随简介更新递增，超过 `MEMHUB_SET_STALE_DAYS`（默认 30 天）未更新会标 stale。
- 检索时 `include_sets=true` 会先命中记忆集简介再下钻成员（`set_hits`）。

### 2.6 vault（口令加密的隐私条目）

- 独立表 `vault(name, blob, updated_at)`；不进任何检索与上下文。
- 加密：`PBKDF2-HMAC-SHA256(pass, salt, 200000)` → 64 字节拆成 `enc_key||mac_key`；AES-256-CBC（调用系统 `openssl enc`）+ HMAC-SHA256 校验，`salt||iv||tag||ct` base64 存 blob。
- 接口：`POST /v1/vault/put`、`GET /v1/vault/get`（口令走 `X-Vault-Pass` 头），MCP 为 `mem_vault_put/get`。

## 3. 检索

`POST /v1/search` 返回 `rows`（+ `_score`、`_rank`、`_snippet`）与 `timings`。

- **意图路由**：按查询词分类 `exact / history / howto / preference / quote / state`，影响过滤与融合权重（`classify_intent`）。
- **关键词路**：FTS5 虚表 `mem_fts`（内容为二元词 grams，`unicode61` 分词）+ LIKE 兜底；`_kw_score` 计算标题 / 关键词 / 正文命中权重。
- **向量路**：embedding 表 `embeddings(id, level, model, dim, hash, vector BLOB)`；启动时把当前模型的向量加载进 numpy 矩阵与范数数组（`vec_index_build`），查询时余弦相似度取 top-N 候选（`MEMHUB_VEC_MIN_COS` 默认 0.20 过滤）。`doc_hash` 变化即视为缺向量。
- **融合**：向量与关键词加权（`MEMHUB_HYBRID_KW_W` 0.10 / `MEMHUB_HYBRID_VEC_W` 0.90）+ RRF 排序融合；近重复结果折叠。
- **加速**：
  - 查询缓存：`MEMHUB_SEARCH_CACHE_TTL`（默认 15 秒），写操作会清空（`bump_version`）。
  - 查询 embedding 缓存（LRU，`MEMHUB_QUERY_EMBED_CACHE` 默认 512）。
  - 标题精确命中走 fast path。
- **可选模式**：`mode=keyword` 跳过向量；`snippet=true` 精简字段；`explain=true` 附 `_rank` 打分分解；`cursor` 游标分页；`/v1/search/batch` 一次多查。
- **过滤器**：`level`（逗号多选）、`project`、`status`、`agent`（`*` 全部）、`subject`、`subcategory`、`kind`、`tag`、`event_id`、`category`、`memory_set`、`as_of`、`known_at`、`include_historical`。
- 没有配置 embedding（`MEMHUB_EMBED_URL` 为空）时服务自动退化为纯关键词检索，功能不缺失。

## 4. 鉴权与权限

- `tokens.json`（默认 server 目录，或 `MEMHUB_TOKENS`）：

  ```json
  {
    "tokens": {"lead": "mh_...", "agent-b": "mh_..."},
    "admin": {"salt": "<hex>", "hash": "<pbkdf2-sha256 hex>"}
  }
  ```

  每个席位一个 Bearer token（`Authorization: Bearer mh_...`），token 与席位名做常量时间比较（`hmac.compare_digest`）。生成用 `deploy/bootstrap_tokens.py`。
- 管理员口令（PBKDF2 200k 轮）用于 `POST /v1/admin/token`：给新席位发 token 或轮换；口令不对 403。
- **规则层写权限**：`level=rules` 只有 `MEMHUB_RULE_WRITERS`（默认 `lead`，逗号可多个）可写；其他席位 403 `rules_readonly`。
- **supervisor 席位**：`MEMHUB_SUPERVISOR`（默认 `lead`）可替他人建事件、改别人事件、写别人的 status 记忆、合并类别。
- 其余层所有有效 token 共享读写。

## 5. 运维

- **缺向量回填**（`backfill_v2.py`）：只处理 active；按 `(model, dim, doc_hash)` 判缺；每批 ≤16 条、每请求 ≤50,000 字符；滑窗节流（100 请求/分、40,000 字符/分）；每日预算（可选读用量 JSON、预留线上额度、自身每日上限）；状态写 `backfill_state.json`，定时器每小时跑一轮，天然断点续跑。
- **健康报告**（`GET /v1/health/report` + `health_weekly.py`）：各层 active/total、未分类、未归集、孤儿类别、同义候选对、简介 stale 的记忆集、向量覆盖率；`health_weekly.py` 对比上一份周报的**退化判据**（未归集>0、孤儿>0、stale>0、未分类>5%、覆盖率下降>5pct、active 下降>10%、同义对激增、未分类激增），只在退化时可选 POST webhook。
- **claude-mem 桥**（`bridge/claude_mem_sync.py`）：只读 claude-mem 本地 SQLite，把新 observation / session summary 映射成 `level=fact` 的记忆写到 memhub；本地 state 文件记录已同步 id，每条只传一次。

## 6. 设计取舍

- **单文件库**：SQLite WAL，一个 DB 文件，备份和搬迁就是拷文件；FTS5 与向量矩阵都是可重建的派生索引。
- **写入即带归属**：每条记忆带 `agent_id`（来源席位）；默认检索按当前席位过滤，`*` 才看全员。
- **事实不覆盖、只更替**：`supersedes + valid_at` 保留旧值，历史可回放。
- **任务状态不放记忆**：事件主表唯一权威，`kind=status` 只是带 `event_id` 的过程快照。
- **向量可选**：无 embedding 服务也能用，配了就有混合检索；embedding 模型名与维度可配，维度不匹配的旧向量会被判缺并回填。

## 7. 重构清单（v1 → v2）

v1 能存能查；v2 在同一个库、同一套 `/v1/*` 路由上，把查询谓词、检索、分类与时间语义整套重做（数据兼容，启动自动迁移）：

| 主题 | v2 改动 |
|---|---|
| 谓词 | current-state 条件（status + `valid_at` / `invalid_at` / `expired_at`）收敛到一处函数，全查询共享 |
| 关键词索引 | FTS5 二元词 `mem_fts`（`unicode61`），`fts_version` 变更自动重建；标题精确命中 fast path；LIKE 兜底 |
| 向量索引 | 启动时把当前模型向量装进 numpy 矩阵与范数数组，按余弦取候选（`MEMHUB_VEC_MIN_COS` 过滤） |
| 查询性能 | 结果缓存 TTL（`MEMHUB_SEARCH_CACHE_TTL`，写操作清空）、查询 embedding LRU、耗时分解 `timings` |
| 排序 | 意图路由（exact / history / howto / preference / quote / state）+ RRF 融合 + 近重复折叠 + `explain` 打分分解 |
| 返回 | `snippet` 精简字段、`cursor` 游标分页、`/v1/search/batch` 批量检索 |
| 分类 | 开放类别注册表（写入即分类、可自创）、别名、`/v1/categories/merge`、`provisional → promoted` 按使用次数升级 |
| 记忆集 | `memory_sets`（简介 100–300 字、`summary_version`、stale 判定）+ 成员角色（primary/related）+ 检索先命中简介 |
| 时间语义 | 双时间：业务时间 `valid_at/invalid_at` + 知识时点 `known_at`；支持 `as_of` 与 `known_at` 查询 |
| 时间线 | `mem_timeline`：单条记忆的取代链 / 项目时间范围 |
| 事件 | 事件主表 revision+1；事件更新时 `kind=status` 快照自动 superseded |
| 健康 | `GET /v1/health/report`（各层 active、未分类、未归集、孤儿类别、同义候选对、stale 记忆集）+ `health_weekly.py` 退化判据 |
| 回填 | `backfill_v2.py`：按 `(model, dim, doc_hash)` 判缺、可续跑、限速、每日预算 |
| 权限 | 规则层写者 / supervisor 席位从硬编码改为环境变量（`MEMHUB_RULE_WRITERS` / `MEMHUB_SUPERVISOR`，默认 `lead`） |
