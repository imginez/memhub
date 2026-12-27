# 变更记录

## v2 · 重构版

**定位**：在原有 memhub（v1）之上重构，不是从零另起的新项目。HTTP 路由与 SQLite 表结构沿用 v1；旧库可直接升级——`ensure_schema()` 自动补列、补索引，`fts_version` 变化时重建 FTS 索引。

**检索与性能**
- 统一 current-state 谓词（status + `valid_at/invalid_at/expired_at`）到一处函数，所有查询共享
- FTS5 二元词索引（`mem_fts`，`unicode61`）；标题精确命中 fast path；LIKE 兜底
- numpy 向量矩阵 + 范数数组常驻内存（`vec_index_build`）
- 查询结果缓存（`MEMHUB_SEARCH_CACHE_TTL` 默认 15s，写操作清空）+ 查询 embedding LRU
- 检索耗时分解（`timings`: fts / embed / vector / hydrate / rank）
- 意图路由（exact / history / howto / preference / quote / state）+ RRF 融合 + 近重复折叠
- `snippet`、`cursor` 游标分页、`/v1/search/batch` 批量检索、`explain` 打分分解

**分类与记忆集**
- 开放类别注册表：写入即分类、可自创；别名 `category_aliases`；合并 `/v1/categories/merge`；`provisional → promoted` 按使用次数（`MEMHUB_CATEGORY_PROMOTE_USES`）
- 记忆集 `memory_sets`：简介 100–300 字、`summary_version`、stale 判定（`MEMHUB_SET_STALE_DAYS`）；检索可先命中记忆集简介再下钻成员

**时间语义**
- 双时间：业务时间 `valid_at/invalid_at` + 知识时点 `known_at`；`as_of` / `known_at` 查询
- `mem_timeline`：一条记忆的取代链，或项目时间范围内的记忆
- `kind=status` 快照绑定 `event_id`，事件更新时自动 superseded，历史保留

**运维**
- 健康报告 `GET /v1/health/report`；`health_weekly.py` 退化判据 + 可选 Trilium 存档 / webhook
- `backfill_v2.py`：缺向量回填（按 `(model, dim, doc_hash)` 判缺、断点续跑、限速、每日预算）

**权限**
- 规则层写者与 supervisor 席位从硬编码改为环境变量：`MEMHUB_RULE_WRITERS`、`MEMHUB_SUPERVISOR`（默认 `lead`）

## v1

- 初始版本：8 层记忆表（soul / user / project / fact / lesson / topic / rules / agent）+ events 主表 + 每席位 Bearer token + 口令加密 vault；`/v1/*` HTTP API 与 MCP 客户端（`mem_*` 工具）。
