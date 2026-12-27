#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""memhub 冒烟测试：起一个临时 server（临时 DB + 临时 tokens.json），把主路径跑一遍。

覆盖：/health、remember、search、inject、rules 层写权限（403）、事件创建/更新、
vault 口令加密（需要 openssl，不在就跳过）、/v1/stats、/v1/health/report。

用法：python3 tests/smoke_test.py
"""
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = os.path.join(ROOT, "server", "server.py")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def req(url, method="GET", body=None, token=None, headers=None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    if headers:
        h.update(headers)
    r = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8"))
        except Exception:
            return e.code, {}


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("  ok -", msg)


def main():
    tmp = tempfile.mkdtemp(prefix="memhub-smoke-")
    tokens_path = os.path.join(tmp, "tokens.json")
    tokens = {
        "tokens": {"lead": "mh_" + secrets.token_urlsafe(32), "worker": "mh_" + secrets.token_urlsafe(32)},
        "admin": {"salt": "00" * 16, "hash": "00" * 32},
    }
    with open(tokens_path, "w", encoding="utf-8") as f:
        json.dump(tokens, f)

    port = free_port()
    env = dict(os.environ)
    env.update({
        "MEMHUB_DB": os.path.join(tmp, "memhub.db"),
        "MEMHUB_TOKENS": tokens_path,
        "MEMHUB_PORT": str(port),
        "MEMHUB_EMBED_URL": "",
        "MEMHUB_RULE_WRITERS": "lead",
        "MEMHUB_SUPERVISOR": "lead",
    })
    env.pop("MEMHUB_BIND", None)
    proc = subprocess.Popen([sys.executable, SERVER], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    base = "http://127.0.0.1:%d" % port
    lead, worker = tokens["tokens"]["lead"], tokens["tokens"]["worker"]
    try:
        for _ in range(150):
            try:
                st, h = req(base + "/health")
                if st == 200 and h.get("ok"):
                    break
            except Exception:
                pass
            if proc.poll() is not None:
                break
            time.sleep(0.1)
        else:
            raise SystemExit("server did not become healthy")
        if proc.poll() is not None:
            out = proc.stdout.read().decode("utf-8", "replace")
            raise SystemExit("server exited early:\n" + out[:2000])

        st, h = req(base + "/health")
        check(st == 200 and h.get("ok") is True, "/health returns ok")

        # --- remember / search / read
        st, r = req(base + "/v1/remember", "POST", {
            "level": "fact", "content": "memhub 冒烟测试条目：检索关键词 冒烟回归",
            "project": "demo", "keywords": ["memhub", "smoke", "冒烟", "回归"],
            "importance": 2}, token=worker)
        check(st == 200 and r.get("ok"), "remember fact (worker seat)")
        mid = r.get("id")
        check(bool(mid), "remember returns id")

        st, r = req(base + "/v1/search", "POST", {"query": "冒烟回归", "k": 5}, token=lead)
        ids = [x.get("id") for x in (r.get("rows") or [])]
        check(st == 200 and mid in ids, "search finds the entry (keyword-only mode)")

        st, r = req(base + "/v1/read?id=" + mid, token=lead)
        check(st == 200 and "冒烟回归" in (r.get("content") or ""), "read returns full content")

        # --- inject bundle
        st, r = req(base + "/v1/inject", token=lead)
        check(st == 200 and all(k in r for k in ("soul", "user", "rules")), "inject returns soul/user/rules")

        # --- rules layer write permission
        st, r = req(base + "/v1/remember", "POST", {
            "level": "rules", "content": "worker 不该写进来",
            "project": "全局", "keywords": ["rules", "deny"], "importance": 2}, token=worker)
        check(st == 403 and r.get("error") == "rules_readonly", "rules layer is read-only for non-writer seat")

        st, r = req(base + "/v1/remember", "POST", {
            "level": "rules", "content": "lead 可以写规则层",
            "project": "全局", "keywords": ["rules", "allow"], "importance": 2}, token=lead)
        check(st == 200 and r.get("ok"), "rules layer writable by rules-writer seat (lead)")

        # --- events
        st, r = req(base + "/v1/event", "POST", {
            "title": "冒烟任务", "project": "demo", "evidence": "smoke"}, token=lead)
        check(st == 200 and r.get("ok"), "create event")
        ev = (r.get("event") or {}).get("event_id")
        check(bool(ev), "event_id returned")

        st, r = req(base + "/v1/event/update", "POST", {
            "event_id": ev, "status": "in_progress", "note": "跑起来了"}, token=lead)
        check(st == 200 and r.get("ok"), "update event status")

        st, r = req(base + "/v1/event?id=" + ev, token=lead)
        check(st == 200 and (r.get("event") or {}).get("status") == "in_progress", "event status persisted")

        # --- stats / health report
        st, r = req(base + "/v1/stats", token=lead)
        check(st == 200 and r.get("total", 0) >= 2, "stats shows entries")
        st, r = req(base + "/v1/health/report", token=lead)
        check(st == 200 and "levels" in r, "health report available")

        # --- vault (needs openssl)
        if shutil.which("openssl"):
            st, r = req(base + "/v1/vault/put", "POST", {
                "name": "demo.secret", "value": "super-secret-value", "pass": "pass1234"}, token=lead)
            check(st == 200 and r.get("ok"), "vault put")
            st, r = req(base + "/v1/vault/get?name=demo.secret", token=lead,
                        headers={"X-Vault-Pass": "pass1234"})
            check(st == 200 and r.get("value") == "super-secret-value", "vault get round-trip")
        else:
            print("  skip - vault (openssl not found)")

        print("SMOKE OK")
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
