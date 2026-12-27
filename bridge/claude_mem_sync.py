#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Mirror new claude-mem observations and session summaries into the cloud memhub.

Runs as a zero-token local bridge: reads claude-mem's local SQLite database,
formats each memory as a memhub entry, POSTs it to /v1/remember, and records
the synced ids in a local state file so each row is uploaded once.

Usage:
  python -X utf8 claude-mem-memhub-sync.py --once
  python -X utf8 claude-mem-memhub-sync.py --dry-run
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

CLAUDE_MEM_DIR = Path(os.environ.get("CLAUDE_MEM_DIR", Path.home() / ".claude-mem"))
DB_PATH = Path(os.environ.get("CLAUDE_MEM_DB", CLAUDE_MEM_DIR / "claude-mem.db"))
STATE_PATH = Path(os.environ.get("CLAUDE_MEM_SYNC_STATE", CLAUDE_MEM_DIR / "memhub-sync-state.json"))
LOCK_PATH = Path(os.environ.get("CLAUDE_MEM_SYNC_LOCK", CLAUDE_MEM_DIR / "memhub-sync.lock"))
LOG_PATH = Path(os.environ.get("CLAUDE_MEM_SYNC_LOG", CLAUDE_MEM_DIR / "logs" / "memhub-sync.log"))
TOKEN_PATH = Path(os.environ.get("MEMHUB_TOKEN_FILE", Path.home() / ".memhub" / "token"))
BASE_URL = os.environ.get("MEMHUB_URL", "http://127.0.0.1:8787").rstrip("/")
DEFAULT_PROJECT = os.environ.get("CLAUDE_MEM_DEFAULT_PROJECT", "default")
BATCH_LIMIT = 40
HTTP_TIMEOUT = 25


def log(msg):
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {msg}\n")
    except OSError:
        pass


def acquire_lock():
    if LOCK_PATH.exists():
        try:
            if time.time() - LOCK_PATH.stat().st_mtime > 600:
                LOCK_PATH.unlink()
            else:
                return False
        except OSError:
            return False
    try:
        fd = os.open(str(LOCK_PATH), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode("ascii"))
        os.close(fd)
        return True
    except FileExistsError:
        return False
    except OSError:
        return False


def release_lock():
    try:
        LOCK_PATH.unlink()
    except OSError:
        pass


def load_state():
    default = {"version": 1, "synced_obs": {}, "synced_summaries": {}, "failed": {}}
    try:
        with STATE_PATH.open("r", encoding="utf-8") as fh:
            state = json.load(fh)
    except Exception:
        return default
    if not isinstance(state, dict):
        return default
    for k in ("synced_obs", "synced_summaries", "failed"):
        if not isinstance(state.get(k), dict):
            state[k] = {}
    state["version"] = 1
    return state


def save_state(state):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".json.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_PATH)


def read_token():
    with TOKEN_PATH.open("r", encoding="utf-8-sig") as fh:
        token = fh.read().strip()
    if not token:
        raise RuntimeError("memhub token file is empty")
    return token


def as_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return [str(x) for x in value if str(x).strip()]
    if isinstance(value, (tuple, set)):
        return [str(x) for x in value if str(x).strip()]
    s = str(value).strip()
    if not s:
        return []
    try:
        parsed = json.loads(s)
        if isinstance(parsed, list):
            return [str(x) for x in parsed if str(x).strip()]
        if parsed is not None:
            return [str(parsed)]
    except Exception:
        pass
    return [s]


def clean_text(value, limit=12000):
    if value is None:
        return ""
    s = str(value).strip()
    s = re.sub(r"\r\n?", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s[:limit]


def map_project(raw):
    p = (raw or "").strip()
    if not p:
        return DEFAULT_PROJECT
    return p


def make_keywords(extra, project, type_name, ident, summary=False):
    seeds = [
        "claude-mem",
        "claude-mem-sync",
        "自动同步",
        "云端记忆",
        project,
        type_name or ("session-summary" if summary else "observation"),
        "session-summary" if summary else f"obs-{ident}",
        "memhub",
        "会话总结" if summary else "观察记录",
    ]
    seeds.extend(extra or [])
    out = []
    lowered = set()
    for raw in seeds:
        s = re.sub(r"\s+", " ", str(raw)).strip()[:32]
        if not s:
            continue
        key = s.lower()
        if key in lowered:
            continue
        lowered.add(key)
        out.append(s)
        if len(out) >= 13:
            break
    pad = 1
    while len(out) < 8:
        cand = f"claude-mem-{pad}"
        pad += 1
        if cand.lower() not in lowered:
            lowered.add(cand.lower())
            out.append(cand)
    return out[:13]


def keyword_parts(texts):
    parts = []
    for t in texts:
        for tok in re.findall(r"[A-Za-z0-9_./-]{3,}|[\u4e00-\u9fff]{2,10}", str(t)):
            tok = tok.strip(".-_/")
            if tok:
                parts.append(tok)
            if len(parts) >= 40:
                return parts
    return parts


def importance_for(obs_type, summary=False):
    if summary:
        return 3
    t = str(obs_type or "").lower()
    if any(x in t for x in ("decision", "bugfix", "feature", "architecture", "security", "refactor")):
        return 3
    return 2


def obs_payload(row):
    ident = str(row["id"])
    raw_project = row["project"] or DEFAULT_PROJECT
    project = map_project(raw_project)
    obs_type = row["type"] or "observation"
    title = clean_text(row["title"] or row["subtitle"] or f"claude-mem observation #{ident}", 300)
    subtitle = clean_text(row["subtitle"], 1000)
    narrative = clean_text(row["narrative"], 6000)
    facts = [clean_text(x, 1200) for x in as_list(row["facts"])]
    concepts = [clean_text(x, 200) for x in as_list(row["concepts"])]
    files_read = as_list(row["files_read"])
    files_modified = as_list(row["files_modified"])
    created_at = row["created_at"] or datetime.now(timezone.utc).isoformat()

    lines = [
        f"[claude-mem:obs:{ident}] 自动同步自 claude-mem",
        f"项目: {raw_project} | 类型: {obs_type} | 时间: {created_at}",
        f"标题: {title}",
    ]
    if subtitle:
        lines.append(f"摘要: {subtitle}")
    if narrative:
        lines.append(f"叙述: {narrative}")
    if facts:
        lines.append("事实:\n" + "\n".join(f"- {x}" for x in facts))
    if concepts:
        lines.append("概念: " + ", ".join(concepts))
    if files_read:
        lines.append("读取文件: " + ", ".join(files_read[:30]))
    if files_modified:
        lines.append("修改文件: " + ", ".join(files_modified[:30]))
    content = clean_text("\n".join(lines))

    extra = keyword_parts([title, subtitle, obs_type, raw_project] + concepts + files_modified[:5])
    keywords = make_keywords(extra, project, obs_type, ident, summary=False)
    tags = ["claude-mem", "auto-sync", f"type:{obs_type}", f"project:{raw_project}", f"claude-mem-obs:{ident}"]
    return {
        "level": "fact",
        "content": content,
        "project": project,
        "keywords": keywords,
        "importance": importance_for(obs_type),
        "kind": "observation",
        "title": title[:160],
        "tags": tags,
        "valid_at": created_at,
    }


def summary_payload(row):
    ident = str(row["id"])
    raw_project = row["project"] or DEFAULT_PROJECT
    project = map_project(raw_project)
    created_at = row["created_at"] or datetime.now(timezone.utc).isoformat()
    fields = [
        ("request", "请求"),
        ("investigated", "排查"),
        ("learned", "结论"),
        ("completed", "完成"),
        ("next_steps", "下一步"),
        ("notes", "备注"),
    ]
    lines = [
        f"[claude-mem:summary:{ident}] 自动同步自 claude-mem 会话总结",
        f"项目: {raw_project} | 时间: {created_at}",
    ]
    for key, label in fields:
        val = clean_text(row[key], 4000)
        if val:
            lines.append(f"{label}: {val}")
    files_read = as_list(row["files_read"])
    files_edited = as_list(row["files_edited"])
    if files_read:
        lines.append("读取文件: " + ", ".join(files_read[:30]))
    if files_edited:
        lines.append("编辑文件: " + ", ".join(files_edited[:30]))
    content = clean_text("\n".join(lines))

    extra = keyword_parts([raw_project] + [str(row[k] or "") for k, _ in fields] + files_edited[:5])
    keywords = make_keywords(extra, project, "session-summary", ident, summary=True)
    title = f"claude-mem 会话总结 #{ident}"
    if row["request"]:
        title = "claude-mem: " + clean_text(row["request"], 120)
    tags = ["claude-mem", "auto-sync", "session-summary", f"project:{raw_project}", f"claude-mem-summary:{ident}"]
    return {
        "level": "fact",
        "content": content,
        "project": project,
        "keywords": keywords,
        "importance": 3,
        "kind": "note",
        "title": title[:160],
        "tags": tags,
        "valid_at": created_at,
    }


def post_to_memhub(token, payload):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        BASE_URL + "/v1/remember",
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": "Bearer " + token,
            "User-Agent": "claude-mem-memhub-sync/1.0",
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=HTTP_TIMEOUT) as resp:
            body = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(body)
            except Exception:
                return resp.status, body
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        return e.code, body
    except Exception as e:
        return None, str(e)


def fetch_rows(con, table):
    con.row_factory = sqlite3.Row
    try:
        cur = con.execute(f"SELECT * FROM {table} ORDER BY CAST(id AS INTEGER) ASC")
        return [dict(r) for r in cur.fetchall()]
    except sqlite3.Error as e:
        log(f"read {table} error: {e}")
        return []


def sync_one(token, payload):
    status, body = post_to_memhub(token, payload)
    if status == 200 and isinstance(body, dict) and body.get("ok"):
        cloud_id = body.get("id") or (body.get("row") or {}).get("id") or ""
        return "ok", str(cloud_id)
    text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    text = text[:300].replace("\n", " ")
    if status is None or status == 408 or status == 429 or (status and status >= 500):
        return "transient", f"HTTP {status}: {text}"
    return "permanent", f"HTTP {status}: {text}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="run one sync cycle (default)")
    ap.add_argument("--dry-run", action="store_true", help="print payload summaries without posting")
    args = ap.parse_args()

    if not args.dry_run and not acquire_lock():
        return 0
    try:
        state = load_state()
        if not DB_PATH.exists():
            log(f"database not found: {DB_PATH}")
            return 2
        token = "" if args.dry_run else read_token()
        con = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True, timeout=10)
        try:
            synced_obs = state["synced_obs"]
            synced_sum = state["synced_summaries"]
            failed = state["failed"]

            obs = fetch_rows(con, "observations")
            summaries = fetch_rows(con, "session_summaries")

            # If the local DB was reset, forget stale higher ids so they can sync again.
            max_obs = max((int(r["id"]) for r in obs), default=0)
            for sid in list(synced_obs):
                if sid.isdigit() and int(sid) > max_obs:
                    synced_obs.pop(sid, None)
            max_sum = max((int(r["id"]) for r in summaries), default=0)
            for sid in list(synced_sum):
                if sid.isdigit() and int(sid) > max_sum:
                    synced_sum.pop(sid, None)

            pending_obs = [r for r in obs if str(r["id"]) not in synced_obs and f"obs:{r['id']}" not in failed]
            pending_sum = [r for r in summaries if str(r["id"]) not in synced_sum and f"sum:{r['id']}" not in failed]
            pending_obs = pending_obs[:BATCH_LIMIT]
            pending_sum = pending_sum[:BATCH_LIMIT]

            if args.dry_run:
                for r in pending_obs[:3]:
                    p = obs_payload(r)
                    print("DRY obs", r["id"], p["project"], len(p["content"]), p["keywords"], p["title"])
                for r in pending_sum[:3]:
                    p = summary_payload(r)
                    print("DRY sum", r["id"], p["project"], len(p["content"]), p["keywords"], p["title"])
                print("pending", len(pending_obs), len(pending_sum))
                return 0

            sent = 0
            for r in pending_obs:
                p = obs_payload(r)
                kind, info = sync_one(token, p)
                if kind == "ok":
                    synced_obs[str(r["id"])] = info
                    save_state(state)
                    sent += 1
                elif kind == "permanent":
                    failed[f"obs:{r['id']}"] = info
                    save_state(state)
                    log(f"obs #{r['id']} rejected permanently: {info}")
                else:
                    log(f"obs #{r['id']} transient failure, will retry: {info}")
                    return 1

            sent_sum = 0
            for r in pending_sum:
                p = summary_payload(r)
                kind, info = sync_one(token, p)
                if kind == "ok":
                    synced_sum[str(r["id"])] = info
                    save_state(state)
                    sent_sum += 1
                elif kind == "permanent":
                    failed[f"sum:{r['id']}"] = info
                    save_state(state)
                    log(f"summary #{r['id']} rejected permanently: {info}")
                else:
                    log(f"summary #{r['id']} transient failure, will retry: {info}")
                    return 1

            if sent or sent_sum:
                log(f"synced obs={sent} summaries={sent_sum} total_obs={len(synced_obs)} total_summaries={len(synced_sum)}")
            return 0
        finally:
            con.close()
    except Exception as e:
        log(f"fatal: {type(e).__name__}: {e}")
        return 2
    finally:
        if not args.dry_run:
            release_lock()


if __name__ == "__main__":
    sys.exit(main())
