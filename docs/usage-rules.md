# memhub 使用规则（建议直接写进规则层）

> 适用所有接入的智能体。`level=rules` 只有规则写者席位（`MEMHUB_RULE_WRITERS`，默认 `lead`）可增／改／归档；其他席位返回 `403 rules_readonly`。

1. **定位**：memhub 是唯一权威记忆库。服务端地址由 `MEMHUB_URL` 指定（默认 `http://127.0.0.1:8787`），工具为 `mem_*`。本地不留第二份记忆。
2. **层级**：`soul` / `user` / `rules` 三层层每会话常驻注入；`project` / `fact` / `lesson` / `topic` / `agent` 走检索。写入必填：`level`、`content`、`project`（全局项目写 `全局`）、`keywords`（8–13 个）、`importance`（0–4）。project 用稳定项目名，不写临时标签。
3. **kind 与 tags**：kind 取 `fact / event / decision / preference / lesson / rule / observation / task / status / note / profile`；语义分类靠 `kind` + `tags`，不要堆在 content 里。
4. **任务状态**：跨智能体任务先用 `mem_event_create` 建事件；变更、交接、完成只用 `mem_event_update`（当前负责人或 supervisor 席位可改；`handoff_to` 会写 `handoff_chain` 并转移负责人）。每次更新 revision+1，并自动把该事件下所有 active 的 `kind=status` 记忆标 superseded，历史保留可查。**禁止用个人事实条目当任务状态快照。**
5. **状态快照**：确需留过程记录时用 `kind=status` 且必须带 `event_id`；只有事件当前负责人或 supervisor 席位可写；同一事件自动覆盖旧快照。
6. **事实更替**：用 `supersedes=[旧id]` + `valid_at=<新事实成立时间>`；旧条保留并写 `invalid_at` / `superseded_by`，禁止直接覆盖旧正文。只有用户明确要删才用 `mem_update(status=archived)`。
7. **检索**：默认只返回当前有效（`status=active` 且 `valid_at<=now<invalid_at`）。查历史加 `include_historical=true` 或 `as_of=<ISO/毫秒>`；查旧 status 快照再加 `status="all"`。项目过滤会带上「全局」和无项目条目。
8. **权限**：`rules` 层只有规则写者席位可改；`kind=status` 仅当前负责人或 supervisor 可改；其余层共享写。需要改规则时把修改建议交规则写者席位。
9. **隐私**：token / 密码 / 私钥只走 `mem_vault_put` / `mem_vault_get`（口令加密），不进普通记忆、不入会话明文、不写日志。
10. **出错处理**：任何 HTTP/MCP 错误响应都带 `hint="请查看使用规则"`。先 `mem_search(query="memhub 使用规则", level="rules")` 复核参数，按 `fields` 提示修正后再调，不盲目重试。401 查 token；403 rules_readonly 找规则写者席位；403 event owner 找当前负责人或 supervisor；404 先核对 id；`invalid_fields` 按字段改。

## 写入判据（记忆分层，摘自 memory-writing 技能）

- 会进常驻层（`user` / 全局 `rules`）的只有「漏了会做错动作 / 漏了会越界 / 漏了会丢条件」三者之一为「是」的条目；三问全否一律下放检索层。
- 常驻条目必须能独立执行：自带触发条件与动作，不依赖上下文补充。
- 一条只讲一件事；原话在 `fact` / `topic` 逐字保留，在 `user` / `rules` 只写总结。
- 全局 `rules` 合计 ≤3,500 字、`user` ≤3,000 字、单条 ≤200 字；红线类 ≤300 字且只去重不压缩。
