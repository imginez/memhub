#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""memhub CLI —— 统一共享记忆服务客户端。
用法：
  python memhub.py stats
  python memhub.py search "关键词" [--k 10] [--level fact,lesson] [--project demo]
  python memhub.py read <id>
  python memhub.py inject
  python memhub.py project <name>
  python memhub.py remember --level fact --content "..." --project demo --keywords 词1,词2 --importance 2
  python memhub.py update --level fact --id <id> [--content ...] [--status stale] ...
  python memhub.py vault-put <name> <value> --pass <口令>
  python memhub.py vault-get <name> --pass <口令>
环境变量：MEMHUB_URL（默认 http://127.0.0.1:8787）、MEMHUB_TOKEN（默认读 ~/.memhub/token）
"""
import argparse, json, os, sys, urllib.request, urllib.parse


def cfg():
    url = os.environ.get("MEMHUB_URL", "http://127.0.0.1:8787").rstrip("/")
    tok = os.environ.get("MEMHUB_TOKEN", "").strip()
    if not tok:
        p = os.environ.get("MEMHUB_TOKEN_FILE", os.path.join(os.path.expanduser("~"), ".memhub", "token"))
        tok = open(p, encoding="utf-8").read().strip()
    return url, tok


def call(method, path, body=None, extra=None):
    url, tok = cfg()
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url + path, data=data, method=method,
                                 headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json; charset=utf-8", **(extra or {})})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8"))
        except Exception:
            return {"error": "HTTP %s" % e.code}


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("stats")
    sub.add_parser("inject")
    s = sub.add_parser("search"); s.add_argument("query"); s.add_argument("--k", type=int, default=10); s.add_argument("--level"); s.add_argument("--project"); s.add_argument("--status", default="active")
    r = sub.add_parser("read"); r.add_argument("id")
    p = sub.add_parser("project"); p.add_argument("name")
    rm = sub.add_parser("remember"); rm.add_argument("--level", default="fact"); rm.add_argument("--content", required=True); rm.add_argument("--project"); rm.add_argument("--keywords", default=""); rm.add_argument("--importance", type=int, default=1); rm.add_argument("--subcategory"); rm.add_argument("--goal"); rm.add_argument("--corrected", action="store_true"); rm.add_argument("--title")
    up = sub.add_parser("update"); up.add_argument("--level", required=True); up.add_argument("--id", required=True); up.add_argument("--content"); up.add_argument("--project"); up.add_argument("--keywords"); up.add_argument("--importance", type=int); up.add_argument("--status"); up.add_argument("--goal"); up.add_argument("--subcategory"); up.add_argument("--title")
    vp = sub.add_parser("vault-put"); vp.add_argument("name"); vp.add_argument("value"); vp.add_argument("--pass", dest="pw", required=True)
    vg = sub.add_parser("vault-get"); vg.add_argument("name"); vg.add_argument("--pass", dest="pw", required=True)
    a = ap.parse_args()
    if a.cmd == "stats":
        out = call("GET", "/v1/stats")
    elif a.cmd == "inject":
        out = call("GET", "/v1/inject")
    elif a.cmd == "search":
        out = call("POST", "/v1/search", {"query": a.query, "k": a.k, "level": a.level, "project": a.project, "status": a.status})
        for x in out.get("rows", []):
            print("[%s] (%s) %s | %s" % (x.get("_score"), x.get("level"), x.get("id"), (x.get("content") or "")[:110].replace("\n", " ")))
        print("rows:", len(out.get("rows", [])))
        return
    elif a.cmd == "read":
        out = call("GET", "/v1/read?id=" + urllib.parse.quote(a.id))
    elif a.cmd == "project":
        out = call("GET", "/v1/project?name=" + urllib.parse.quote(a.name))
    elif a.cmd == "remember":
        b = {"level": a.level, "content": a.content, "keywords": [k for k in a.keywords.split(",") if k], "importance": a.importance}
        for k in ("project", "subcategory", "goal", "title"):
            if getattr(a, k): b[k] = getattr(a, k)
        if a.corrected: b["corrected"] = True
        out = call("POST", "/v1/remember", b)
    elif a.cmd == "update":
        b = {"level": a.level, "id": a.id}
        for k in ("content", "project", "importance", "status", "goal", "subcategory", "title"):
            if getattr(a, k) is not None: b[k] = getattr(a, k)
        if a.keywords: b["keywords"] = [k for k in a.keywords.split(",") if k]
        out = call("POST", "/v1/update", b)
    elif a.cmd == "vault-put":
        out = call("POST", "/v1/vault/put", {"name": a.name, "value": a.value, "pass": a.pw})
    elif a.cmd == "vault-get":
        out = call("GET", "/v1/vault/get?name=" + urllib.parse.quote(a.name), extra={"X-Vault-Pass": a.pw})
    print(json.dumps(out, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
