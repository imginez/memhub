#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""memhub MCP stdio server —— 把统一共享记忆（memhub HTTP API）包成 MCP 工具。
env: MEMHUB_URL（默认 http://127.0.0.1:8787）、MEMHUB_TOKEN 或 MEMHUB_TOKEN_FILE（默认 ~/.memhub/token）。
"""
import json, os, sys, urllib.error, urllib.request, urllib.parse

URL = os.environ.get("MEMHUB_URL", "http://127.0.0.1:8787").rstrip("/")
TOKEN_FILE = os.environ.get("MEMHUB_TOKEN_FILE", os.path.join(os.path.expanduser("~"), ".memhub", "token"))


def token():
    t = os.environ.get("MEMHUB_TOKEN", "").strip()
    if not t:
        t = open(TOKEN_FILE, encoding="utf-8").read().strip()
    return t


def call(method, path, body=None, extra=None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(URL + path, data=data, method=method,
                                 headers={"Authorization": "Bearer " + token(), "Content-Type": "application/json; charset=utf-8", **(extra or {})})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            obj = json.loads(e.read().decode("utf-8"))
            if isinstance(obj, dict):
                obj.setdefault("hint", "请查看使用规则")
            return obj
        except Exception:
            return {"error": "HTTP %s" % e.code, "hint": "请查看使用规则"}
    except Exception as e:
        return {"error": str(e), "hint": "请查看使用规则"}


TOOLS = [
    {"name": "mem_stats", "description": "统一记忆库统计（各层 active 数、事件数）", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "mem_search", "description": "检索统一记忆库。默认只返回当前有效（status=active 且 valid_at<=now<invalid_at）的条目；历史查询加 include_historical 或 as_of（ISO8601/毫秒）。", "inputSchema": {"type": "object", "properties": {
        "query": {"type": "string", "description": "检索词（必填）"}, "k": {"type": "integer", "description": "条数上限 1-200，默认 10"}, "level": {"type": "string", "description": "可选，逗号多选 fact,lesson,topic,rules,agent 等"}, "project": {"type": "string", "description": "可选，按项目过滤"}, "agent": {"type": "string", "description": "可选，agent_id 过滤；* 看全部（默认不过滤）"}, "subject": {"type": "string", "description": "可选，仅 agent 板块：档案主体（如 lead / agent-a / user，可自定义）"}, "subcategory": {"type": "string", "description": "可选，仅 agent 板块：capability / self_impression / user_impression / rules"}, "status": {"type": "string", "default": "active", "description": "active / stale / archived / superseded / all"}, "kind": {"type": "string", "description": "fact/event/decision/preference/lesson/rule/observation/task/status/note/profile"}, "tag": {"type": "string", "description": "只返回 tags 含该标签的条目"}, "event_id": {"type": "string", "description": "只返回该事件关联的条目"}, "category": {"type": "string", "description": "按开放类别过滤（如 学业/期末考试）"}, "memory_set": {"type": "string", "description": "按记忆集过滤（id 或名称）"}, "as_of": {"type": "string", "description": "历史时点查询（ISO8601 或毫秒时间戳）；返回该时刻有效的条目"}, "known_at": {"type": "string", "description": "知识时点：只返回该时刻已知的条目"}, "include_historical": {"type": "boolean", "description": "true 时包含已被 invalid_at/superseded 的旧条目"}, "mode": {"type": "string", "description": "hybrid（默认）或 keyword"}, "snippet": {"type": "boolean", "description": "true 时只返回精简字段 + snippet"}, "explain": {"type": "boolean", "description": "true 时附 _rank 打分分解"}, "include_sets": {"type": "boolean", "description": "true 时附 set_hits（先命中记忆集）"}, "cursor": {"type": "string", "description": "上一页返回的 next_cursor"}}, "required": ["query"]}},
    {"name": "mem_categories", "description": "列出 memhub 开放类别注册表（名称/层级/状态/使用次数/别名）。", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "mem_memory_sets", "description": "列出记忆集（含简介、版本、成员数）；传 id 或 name 时返回该集详情与成员。", "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}}},
    {"name": "mem_timeline", "description": "时间线：传 memory_id 返回该条记忆的取代链；或传 project/from/to 返回时间范围内的记忆。", "inputSchema": {"type": "object", "properties": {"memory_id": {"type": "string"}, "project": {"type": "string"}, "from": {"type": "string"}, "to": {"type": "string"}, "limit": {"type": "integer"}, "level": {"type": "string"}}}},
    {"name": "mem_read", "description": "按 id 读取一条记忆全文", "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
    {"name": "mem_project", "description": "读某项目的 project 层记忆全景", "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
    {"name": "mem_events", "description": "列出任务事件主表（可按 project/status/owner 过滤，默认最多 50 条）", "inputSchema": {"type": "object", "properties": {"project": {"type": "string"}, "status": {"type": "string"}, "owner": {"type": "string"}, "limit": {"type": "integer"}}}},
    {"name": "mem_event_get", "description": "读取单个任务事件及关联的 status 记忆历史", "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
    {"name": "mem_event_create", "description": "创建任务事件（权威状态源）。status: open/in_progress/blocked/handoff/done/cancelled；current_owner 默认创建者，只有 supervisor 席位（MEMHUB_SUPERVISOR，默认 lead）可指定他人。", "inputSchema": {"type": "object", "properties": {"title": {"type": "string"}, "project": {"type": "string"}, "status": {"type": "string"}, "current_owner": {"type": "string"}, "evidence": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string"}}}, "required": ["title", "project"]}},
    {"name": "mem_event_update", "description": "更新任务事件（当前负责人或 supervisor 席位可改）。每次更新 revision+1；自动把该事件下所有 active 的 kind=status 旧记忆标为 superseded。handoff_to 会写入 handoff_chain 并转移负责人。完成后旧状态记忆自动失效，历史仍可查。", "inputSchema": {"type": "object", "properties": {"event_id": {"type": "string"}, "status": {"type": "string", "description": "open/in_progress/blocked/handoff/done/cancelled"}, "current_owner": {"type": "string"}, "handoff_to": {"type": "string"}, "handoff_note": {"type": "string"}, "note": {"type": "string"}, "evidence": {"type": "string"}, "title": {"type": "string"}, "project": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string"}}}, "required": ["event_id"]}},
    {"name": "mem_inject", "description": "取 session 注入包：soul/user/rules 全量 active", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "mem_remember", "description": "写入一条统一记忆。必填：level、content、project（全局写 全局）、keywords（8-13 个）、importance（0-4）；缺项会返回 fields 提示。注意：level=rules 规则层只有规则写者席位（MEMHUB_RULE_WRITERS，默认 lead）可写，其他席位只读（服务端返回 403 rules_readonly）。支持 kind/tags/valid_at/invalid_at/event_id/supersedes。kind=status 必须带 event_id，且只允许该事件当前负责人或 supervisor 席位写入；会自动把同事件旧 status 记忆标为 superseded。传 supersedes=[旧id] 会让旧事实在 valid_at 起失效但保留历史。", "inputSchema": {"type": "object", "properties": {
        "level": {"type": "string", "enum": ["soul", "user", "project", "fact", "lesson", "topic", "rules", "agent"], "description": "记忆层级（必填）"},
        "content": {"type": "string", "description": "内容（必填）"},
        "project": {"type": "string", "description": "项目名或 全局（project/fact/lesson/topic/rules/agent 必填）"},
        "keywords": {"type": "array", "items": {"type": "string"}, "description": "检索关键词数组，建议 8-13 个（必填）"},
        "importance": {"type": "integer", "description": "重要性 0-4（必填，默认 1）"},
        "subcategory": {"type": "string", "description": "project 层：overview/structure/decisions/quotes/ops/todo；agent 层：capability/self_impression/user_impression/rules"},
        "subject": {"type": "string", "description": "仅 agent 层：档案主体（如 lead / agent-a / user，可自定义）"},
        "shared_with": {"type": "array", "items": {"type": "string"}, "description": "仅 agent 层：共用该规则/条目的其他智能体 id"},
        "goal": {"type": "string", "description": "仅 topic 层：目标句"},
        "corrected": {"type": "boolean", "description": "仅 lesson：是否用户纠正"},
        "kind": {"type": "string", "description": "fact/event/decision/preference/lesson/rule/observation/task/status/note/profile"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "valid_at": {"type": "string", "description": "事实开始成立的时间（ISO8601 或毫秒时间戳）"},
        "invalid_at": {"type": "string", "description": "事实失效时间（可后补）"},
        "event_id": {"type": "string", "description": "关联的任务事件 id"},
        "supersedes": {"type": "array", "items": {"type": "string"}, "description": "被本条取代的旧记忆 id 列表；旧条会设 invalid_at/superseded_by"},
        "categories": {"type": "array", "items": {"type": "string"}, "description": "开放类别（写入即分类，可自创；如 [\"学业/期末考试\"]）"},
        "memory_set": {"oneOf": [{"type": "string"}, {"type": "object"}], "description": "主记忆集：已有集的 id/名称，或 {name, summary(100-300字)} 现场建集"},
        "memory_sets": {"type": "array", "items": {"type": "string"}, "description": "相关（related）记忆集 id 列表"},
        "known_at": {"type": "string", "description": "知识时点（ISO8601 或毫秒时间戳，默认写入时刻）"},
        "title": {"type": "string"}}, "required": ["level", "content", "project", "keywords", "importance"]}},
    {"name": "mem_update", "description": "更新一条统一记忆（status=active/stale/archived/superseded）。注意：level=rules 规则层只有规则写者席位（MEMHUB_RULE_WRITERS）可改；kind=status 的条目仅事件当前负责人或 supervisor 席位可改。", "inputSchema": {"type": "object", "properties": {
        "level": {"type": "string"}, "id": {"type": "string"}, "content": {"type": "string"}, "project": {"type": "string"}, "keywords": {"type": "array", "items": {"type": "string"}},
        "importance": {"type": "integer"}, "status": {"type": "string"}, "goal": {"type": "string"}, "subcategory": {"type": "string"}, "title": {"type": "string"},
        "subject": {"type": "string"}, "shared_with": {"type": "array", "items": {"type": "string"}},
        "kind": {"type": "string"}, "tags": {"type": "array", "items": {"type": "string"}}, "valid_at": {"type": "string"}, "invalid_at": {"type": "string"}, "event_id": {"type": "string"},
        "categories": {"type": "array", "items": {"type": "string"}}, "memory_set": {"type": "string"}, "memory_sets": {"type": "array", "items": {"type": "string"}}, "known_at": {"type": "string"}}, "required": ["level", "id"]}},
    {"name": "mem_vault_get", "description": "口令解密读取隐私条目（vault）", "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}, "pass": {"type": "string"}}, "required": ["name", "pass"]}},
    {"name": "mem_vault_put", "description": "口令加密写入隐私条目（vault）", "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}, "value": {"type": "string"}, "pass": {"type": "string"}}, "required": ["name", "value", "pass"]}},
]


def run_tool(name, a):
    if name == "mem_stats":
        return call("GET", "/v1/stats")
    if name == "mem_search":
        return call("POST", "/v1/search", {"query": a.get("query", ""), "k": a.get("k", 10), "level": a.get("level"), "project": a.get("project"), "status": a.get("status", "active"), "agent": a.get("agent"), "subject": a.get("subject"), "subcategory": a.get("subcategory"), "kind": a.get("kind"), "tag": a.get("tag"), "event_id": a.get("event_id"), "category": a.get("category"), "memory_set": a.get("memory_set"), "as_of": a.get("as_of"), "known_at": a.get("known_at"), "include_historical": a.get("include_historical", False), "mode": a.get("mode", "hybrid"), "snippet": a.get("snippet", False), "explain": a.get("explain", False), "include_sets": a.get("include_sets", False), "cursor": a.get("cursor")})
    if name == "mem_categories":
        return call("GET", "/v1/categories")
    if name == "mem_memory_sets":
        if a.get("id"):
            return call("GET", "/v1/memory_set?id=" + urllib.parse.quote(a["id"]))
        return call("GET", "/v1/memory_sets")
    if name == "mem_timeline":
        qs = urllib.parse.urlencode({k: a[k] for k in ("memory_id", "project", "from", "to", "limit", "level") if a.get(k) not in (None, "")})
        return call("GET", "/v1/timeline" + ("?" + qs if qs else ""))
    if name == "mem_read":
        return call("GET", "/v1/read?id=" + urllib.parse.quote(a["id"]))
    if name == "mem_project":
        return call("GET", "/v1/project?name=" + urllib.parse.quote(a["name"]))
    if name == "mem_events":
        qs = urllib.parse.urlencode({k: a[k] for k in ("project", "status", "owner", "limit") if a.get(k) not in (None, "")})
        return call("GET", "/v1/events" + ("?" + qs if qs else ""))
    if name == "mem_event_get":
        return call("GET", "/v1/event?id=" + urllib.parse.quote(a["id"]))
    if name == "mem_event_create":
        return call("POST", "/v1/event", dict(a))
    if name == "mem_event_update":
        return call("POST", "/v1/event/update", dict(a))
    if name == "mem_inject":
        return call("GET", "/v1/inject")
    if name == "mem_remember":
        b = dict(a)
        b.setdefault("level", "fact")
        return call("POST", "/v1/remember", b)
    if name == "mem_update":
        return call("POST", "/v1/update", dict(a))
    if name == "mem_vault_get":
        return call("GET", "/v1/vault/get?name=" + urllib.parse.quote(a["name"]), extra={"X-Vault-Pass": a.get("pass", "")})
    if name == "mem_vault_put":
        return call("POST", "/v1/vault/put", {"name": a["name"], "value": a["value"], "pass": a["pass"]})
    return {"error": "unknown tool"}


def send(o):
    sys.stdout.write(json.dumps(o, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def instructions():
    try:
        inj = call("GET", "/v1/inject")
    except Exception as e:
        return "云端记忆库 memhub 不可达：%s" % e
    if isinstance(inj, dict) and inj.get("error"):
        return "云端记忆库 memhub 返回错误：%s" % inj.get("error")
    out = ["你在使用云端统一记忆库 memhub（唯一权威库，本地不留记忆）。",
           "写入必须调用 mem_remember 并填齐：level(soul/user/project/fact/lesson/topic/rules/agent)、content、project（全局写 全局）、keywords(数组)、importance(0-4)。缺项时服务端返回 fields 提示缺什么，按提示补齐后重试。level=rules 规则层只有规则写者席位（MEMHUB_RULE_WRITERS，默认 lead）可写，其他席位只读（服务端返回 403 rules_readonly）。",
           "记忆字段：kind(fact/event/decision/preference/lesson/rule/observation/task/status/note/profile)、tags(数组)、valid_at/invalid_at(ISO8601 或毫秒；事实有效期)、event_id、supersedes(旧记忆 id 数组)。默认检索只返回当前有效；历史查询用 include_historical 或 as_of（status=all 配合查旧 status 快照）。",
           "任务接力/状态：先用 mem_event_create 建事件；状态变化、交接、完成一律用 mem_event_update（当前负责人或 supervisor 可改；handoff_to 写交接链）。每次更新 revision+1，并自动把该事件所有旧 kind=status 记忆标 superseded，历史保留可查。不要用个人记忆快照代替事件主表状态；写 status 记忆必须带 event_id，且只有当前负责人或 supervisor 可写。",
           "调用出错：所有错误响应都带 hint=\"请查看使用规则\"；先 mem_search(query=\"memhub 使用规则\", level=\"rules\") 查规则，按 fields 提示修正后再调用，不盲目重试。",
           "检索：mem_search(query，必填)；看项目：mem_project(name)；事件：mem_events / mem_event_get(id)；读单条：mem_read(id)；更新：mem_update(level,id,...)；隐私条目：mem_vault_put/get；会话注入：mem_inject。",
           "每条记忆带 agent_id；检索可加 agent 参数（缺省本人，* 看全部）。",
           "开放类别与记忆集（2026-12-27 起）：mem_remember/mem_update 可带 categories(数组，写入即分类，可自创类别无需审批)、memory_set(集 id/名称，或 {name,summary 100-300字} 现场建集)、memory_sets(相关集)；写入回执里有 category_receipt/classification_pending。mem_search 可加 category、memory_set、known_at(知识时点)、snippet、include_sets；看目录用 mem_categories / mem_memory_sets；取代链与时间线用 mem_timeline。",
           "agent 板块（智能体档案）：level=agent，subcategory=capability（MCP 与技能）/self_impression（对自己的印象）/user_impression（对主人的印象，各人各写可重叠）/rules（规则，共用填 shared_with）；subject=档案主体（如 lead / agent-a / user）。"]
    titles = {"soul": "关于 AI 自身", "user": "关于 user", "rules": "设计原则 / 行为准则"}
    for lv in ("soul", "user", "rules"):
        rows = inj.get(lv) or []
        if not rows:
            continue
        out.append("")
        out.append("===== %s（%d 条）=====" % (titles[lv], len(rows)))
        for r in rows:
            out.append("- [%s] %s" % (r.get("level", lv), (r.get("content") or "").strip()))
    return "\n".join(out)


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        mid = msg.get("id")
        method = msg.get("method")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": (msg.get("params") or {}).get("protocolVersion", "2024-11-05"),
                 "capabilities": {"tools": {}}, "serverInfo": {"name": "memhub", "version": "1.0.0"},
                 "instructions": instructions()}})
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            p = msg.get("params") or {}
            try:
                res = run_tool(p.get("name"), p.get("arguments") or {})
                is_err = bool(isinstance(res, dict) and res.get("error"))
                if is_err:
                    res = dict(res)
                    res.setdefault("hint", "请查看使用规则")
                send({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}], "isError": is_err}})
            except Exception as e:
                send({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": json.dumps({"error": str(e), "hint": "请查看使用规则"}, ensure_ascii=False)}], "isError": True}})
        elif mid is not None:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found"}})


if __name__ == "__main__":
    try:
        sys.stdin.reconfigure(encoding="utf-8")
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    main()
