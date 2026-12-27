# 服务器部署版

> 本文是「服务器部署版」的安装说明：多个智能体、多台机器共用一套记忆。只在一台电脑上自己用，看 README 的「个人使用版」就够了。

## 1. 依赖

- Python 3.10+（标准库：`http.server`、`sqlite3`、`urllib`、`hmac`、`hashlib`）
- SQLite 编译带 **FTS5**（多数发行版自带；缺了也能跑，只是关键词路退化为 LIKE）
- 可选：`numpy`（向量检索矩阵；没有就纯关键词）
- 可选：`openssl` 可执行文件（vault 加解密用 `openssl enc -aes-256-cbc`）
- 可选：一个 OpenAI 兼容的 `/v1/embeddings` 端点（配了才有混合检索）
- systemd 单元（仅 Linux 常驻/定时需要）

## 2. 五分钟跑起来

```bash
git clone <this repo> memhub && cd memhub

# 1) 生成 tokens.json（管理员口令 + 至少一个席位 token）
python3 deploy/bootstrap_tokens.py --agent lead --agent agent-b
#   输出会分别给你 lead / agent-b 两个 mh_... token，写进 ~/.memhub/token（只给对应席位）

# 2) 起服务（默认监听 127.0.0.1:8787，库在 server/memhub.db）
python3 server/server.py

# 3) 冒烟：写一条再查回来
export MEMHUB_TOKEN='mh_你的lead席位token'
python3 client/memhub_cli.py remember --level fact --content "memhub 已经跑起来了" \
    --project demo --keywords memhub,smoke,启动 --importance 2
python3 client/memhub_cli.py search "跑起来"
python3 client/memhub_cli.py inject
```

**要让别的机器/容器连进来**：用 `MEMHUB_BIND` 显式列绑定地址，例如
`MEMHUB_BIND=127.0.0.1:8787,10.0.0.5:8787`；或保持本机监听、前面挂反向代理 / SSH 隧道 / WireGuard。对外暴露请只走 HTTPS 并守好 token。

## 3. 环境变量（服务端 `server.py`）

| 变量 | 默认 | 说明 |
|---|---|---|
| `MEMHUB_DB` | `server/memhub.db` | SQLite 库路径；首次启动自动建表 |
| `MEMHUB_TOKENS` | `server/tokens.json` | 席位 token 与管理员口令哈希 |
| `MEMHUB_PORT` | `8787` | 监听端口（未设 `MEMHUB_BIND` 时生效，只听 127.0.0.1） |
| `MEMHUB_BIND` | 空 | `host:port[,host:port]`，显式覆盖全部监听地址 |
| `MEMHUB_RULE_WRITERS` | `lead` | 可写 `rules` 层的席位（逗号多选） |
| `MEMHUB_SUPERVISOR` | `lead` | 超级席位（代他人建事件、改别人的事件、合并类别） |
| `MEMHUB_DEFAULT_AGENT` | `local` | 老数据没有 `agent_id` / `source_session` 时的兜底归属 |
| `MEMHUB_EMBED_URL` | 空（关闭向量） | OpenAI 兼容 embedding 端点，如 `http://127.0.0.1:8791/v1/embeddings` |
| `MEMHUB_EMBED_MODEL` | `embedding-model` | 写入 embeddings 表的模型名；换模型会触发全量回填 |
| `MEMHUB_EMBED_DIM` | `2560` | 向量维度；须与端点返回一致，否则报 shape mismatch |
| `MEMHUB_EMBED_KEYFILE` | 空 | 一行 Bearer key 的文件（热读，mtime 变了重载） |
| `MEMHUB_EMBED_KEY` | 空 | 不落文件时的 Bearer key（`MEMHUB_EMBED_KEYFILE` 为空时用） |
| `MEMHUB_EMBED_TIMEOUT` | `20` | embedding 请求超时（秒） |
| `MEMHUB_EMBED_MAX_CHARS` | `3000` | 单条记忆送去 embedding 的最大字符 |
| `MEMHUB_HYBRID_KW_W` / `MEMHUB_HYBRID_VEC_W` | `0.10` / `0.90` | 混合检索两路权重 |
| `MEMHUB_VEC_MIN_COS` | `0.20` | 向量候选最低余弦 |
| `MEMHUB_SEARCH_CACHE_TTL` | `15` | 检索结果缓存秒数（写操作清空） |
| `MEMHUB_QUERY_EMBED_CACHE` | `512` | 查询 embedding LRU 条数 |
| `MEMHUB_CATEGORY_PROMOTE_USES` | `3` | 类别被用多少次后 `provisional → promoted` |
| `MEMHUB_SET_STALE_DAYS` | `30` | 记忆集简介多少天未更新算 stale |

客户端（`client/`）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `MEMHUB_URL` | `http://127.0.0.1:8787` | 服务端地址 |
| `MEMHUB_TOKEN` | 空 | 直接给 token（优先） |
| `MEMHUB_TOKEN_FILE` | `~/.memhub/token` | token 文件（一行，不要有别的） |

`backfill_v2.py` 可选：`MEMHUB_USAGE_FILE`（`{"date":"YYYY-MM-DD","chars":N}` 的用量文件）、`MEMHUB_DAILY_LIMIT`（默认 2000000）、`MEMHUB_RESERVE_ONLINE`（默认 450000）、`MEMHUB_DAILY_BACKFILL_CAP`（默认 1200000）、`MEMHUB_REPORT_DIR`（默认 `server/reports/`）。

`health_weekly.py` 可选：`MEMHUB_REPORT_DIR`、`MEMHUB_TRILIUM_ETAPI`、`MEMHUB_TRILIUM_TOKEN_FILE`、`MEMHUB_TRILIUM_PARENT`、`MEMHUB_WEBHOOK_URL`（退化时 POST `{"text": "..."}`）。

## 4. systemd 常驻（Linux）

```bash
# 约定路径：代码 /opt/memhub，数据 /var/lib/memhub，配置 /etc/memhub，日志 /var/log/memhub
sudo mkdir -p /opt/memhub /var/lib/memhub/reports /etc/memhub /var/log/memhub
sudo cp server/*.py /opt/memhub/
sudo cp deploy/memhub*.service deploy/memhub*.timer /etc/systemd/system/

# tokens.json 放 /etc/memhub/（bootstrap 写到 --out）
python3 deploy/bootstrap_tokens.py --agent lead --out /etc/memhub/tokens.json
sudo chmod 600 /etc/memhub/tokens.json

# 可选：/etc/memhub/memhub.env 写 MEMHUB_EMBED_URL / MEMHUB_EMBED_MODEL / MEMHUB_EMBED_DIM ...
sudo systemctl daemon-reload
sudo systemctl enable --now memhub.service
sudo systemctl enable --now memhub-backfill.timer memhub-health-weekly.timer
curl -s http://127.0.0.1:8787/health
```

注意：

- `memhub.service` 的 `Environment=` 与单元文件里的路径是一套示例约定；改目录就一起改。
- 回填/健康周报的 unit 里写的是 `/var/lib/memhub/...`，与 `memhub.service` 的 `MEMHUB_DB` 保持一致。
- 单元文件里没有开任何对外监听；要对外就走反向代理或隧道，不要直接把 8787 暴露到公网。

## 5. 备份与升级

- 备份：`sqlite3 /var/lib/memhub/memory.db ".backup '/backup/memory-$(date +%F).db'"`（WAL 模式下不要直接 hot-copy 正在写的库文件）；`tokens.json` 另行保管。
- 升级：替换 `/opt/memhub/server.py` 后 `systemctl restart memhub`；`ensure_schema()` 会补列/补索引/FTS 版本变更时自动重建索引。
- embeddings 是派生索引：改模型或维度后由 `backfill_v2.py`（定时器每小时）补齐；`GET /v1/health/report` 可看覆盖率。
