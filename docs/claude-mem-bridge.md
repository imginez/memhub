# claude-mem → memhub 桥

`bridge/claude_mem_sync.py` 是一个**零模型调用**的本地同步脚本：只读 claude-mem 的本地 SQLite，把新的 observation 与 session summary 转成 memhub 的 `level=fact` 记忆写进去；每条只传一次。

## 怎么跑

```bash
# 预览（不写 memhub、不需要 token）
python3 bridge/claude_mem_sync.py --dry-run

# 真跑一轮（默认就是一轮）
python3 bridge/claude_mem_sync.py --once
```

建议用计划任务（Windows 任务计划 / cron）每几分钟跑一轮；脚本内有文件锁（`LOCK_PATH`），不惧重叠触发。

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `CLAUDE_MEM_DIR` | `~/.claude-mem` | claude-mem 数据目录 |
| `CLAUDE_MEM_DB` | `<CLAUDE_MEM_DIR>/claude-mem.db` | 只读打开（`mode=ro`） |
| `CLAUDE_MEM_SYNC_STATE` | `<CLAUDE_MEM_DIR>/memhub-sync-state.json` | 已同步 id 与永久失败记录 |
| `CLAUDE_MEM_SYNC_LOCK` | `<CLAUDE_MEM_DIR>/memhub-sync.lock` | 单实例锁 |
| `CLAUDE_MEM_SYNC_LOG` | `<CLAUDE_MEM_DIR>/logs/memhub-sync.log` | 日志 |
| `CLAUDE_MEM_DEFAULT_PROJECT` | `default` | claude-mem 行没有 project 时的归属 |
| `MEMHUB_URL` | `http://127.0.0.1:8787` | memhub 地址 |
| `MEMHUB_TOKEN_FILE` | `~/.memhub/token` | 席位 token 文件 |

## 映射规则

- 表：`observations` → `kind=observation`；`session_summaries` → `kind=note`（importance=3）。
- `level=fact`；`content` 形如 `[claude-mem:obs:<id>] 自动同步自 claude-mem` + 项目/类型/时间/标题/摘要/叙述/事实/概念/读取与修改的文件。
- `keywords` 由标题、类型、项目、概念、文件名自动拼 8–13 个；`tags` 带 `claude-mem`、`auto-sync`、`type:*`、`project:*`、`claude-mem-obs:<id>`。
- `valid_at` 用 claude-mem 的 `created_at`。
- 状态文件按 id 记录；本机 claude-mem 库被重建（max id 变小）时自动清掉失效的已同步记录。
- 永久失败（4xx 且不是 408/429）记入 `failed` 列表，不再重试；临时失败（网络错误/408/429/5xx）本轮中断、下轮重试。
