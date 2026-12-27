#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""memhub 缺向量回填 v2（分批 / 断点可续 / 限速 / 每日预算）。

- 只处理 active 记忆；按 (model, dim, doc_hash) 判缺 → 可重复运行、天然断点续跑。
- 每批 ≤16 条，每请求 ≤50,000 字符。
- 自身节流：≤100 请求/分钟、≤40,000 字符/分钟，给线上检索留足余量。
- 每日预算：可选读 MEMHUB_USAGE_FILE（{"date":"YYYY-MM-DD","chars":N}，全服务字符/日上限 MEMHUB_DAILY_LIMIT），
  每天给线上检索预留 MEMHUB_RESERVE_ONLINE 字符，回填自身每日累计上限 MEMHUB_DAILY_BACKFILL_CAP；
  预算用完就干净退出，下一轮（定时器）自动接着跑。
- 状态/日志：MEMHUB_REPORT_DIR/backfill_state.json / backfill.log（默认 server/reports/）
"""
import json, os, sys, time, urllib.error

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import server as S

USAGE_FILE = os.environ.get("MEMHUB_USAGE_FILE", "")
DAILY_LIMIT = int(os.environ.get("MEMHUB_DAILY_LIMIT", "2000000"))
RESERVE_ONLINE = int(os.environ.get("MEMHUB_RESERVE_ONLINE", "450000"))
DAILY_BACKFILL_CAP = int(os.environ.get("MEMHUB_DAILY_BACKFILL_CAP", "1200000"))
OUTDIR = os.environ.get("MEMHUB_REPORT_DIR", os.path.join(_HERE, "reports"))
STATE_FILE = os.path.join(OUTDIR, "backfill_state.json")
LOG_FILE = os.path.join(OUTDIR, "backfill.log")
BATCH = 16
MAX_REQ_CHARS = 50000
MAX_REQ_PER_MIN = 100
MAX_CHARS_PER_MIN = 40000


def log(msg):
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def used_today():
    if not USAGE_FILE:
        return 0
    try:
        with open(USAGE_FILE, encoding="utf-8") as f:
            o = json.load(f)
        if o.get("date") == time.strftime("%Y-%m-%d"):
            return int(o.get("chars", 0))
    except Exception:
        pass
    return 0


def remaining_today():
    return DAILY_LIMIT - used_today() - RESERVE_ONLINE


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def backfill_spent_prev():
    st = load_state()
    if st.get("day") == time.strftime("%Y-%m-%d"):
        return int(st.get("chars_today", 0))
    return 0


def budget_left(spent_total_today):
    """spent_total_today = 今日前序轮次 + 本轮已发字符（不要重复计入）。"""
    day_cap = DAILY_BACKFILL_CAP - spent_total_today
    return max(0, min(day_cap, remaining_today()))


def save_state(d):
    try:
        os.makedirs(OUTDIR, exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
    except Exception as e:
        log("save_state failed: %s" % e)


def count_remaining(c):
    have = {}
    for r in c.execute("SELECT id, model, dim, hash FROM embeddings").fetchall():
        have[r["id"]] = (r["model"], r["dim"], r["hash"])
    n = 0
    for lv in S.LEVELS:
        for r in c.execute("SELECT * FROM %s WHERE status='active'" % lv).fetchall():
            txt = S.doc_text(lv, r)
            h = S.doc_hash(lv, txt)
            cur = have.get(r["id"])
            if cur and cur[0] == S.EMBED_MODEL and cur[1] == S.EMBED_DIM and cur[2] == h:
                continue
            n += 1
    return n


def compute_todo(c):
    have = {}
    for r in c.execute("SELECT id, model, dim, hash FROM embeddings").fetchall():
        have[r["id"]] = (r["model"], r["dim"], r["hash"])
    todo = []
    for lv in S.LEVELS:
        for r in c.execute("SELECT * FROM %s WHERE status='active'" % lv).fetchall():
            txt = S.doc_text(lv, r)
            h = S.doc_hash(lv, txt)
            cur = have.get(r["id"])
            if cur and cur[0] == S.EMBED_MODEL and cur[1] == S.EMBED_DIM and cur[2] == h:
                continue
            todo.append((lv, r["id"], txt, h))
    return todo


def next_batch(todo, i):
    """从 i 起取 ≤BATCH 条且总字符 ≤MAX_REQ_CHARS 的一批。"""
    chunk = []
    chars = 0
    while i + len(chunk) < len(todo) and len(chunk) < BATCH:
        ln = len(todo[i + len(chunk)][2])
        if chunk and chars + ln > MAX_REQ_CHARS:
            break
        chunk.append(todo[i + len(chunk)])
        chars += ln
    return chunk, chars


def main():
    os.makedirs(OUTDIR, exist_ok=True)
    t_start = time.time()
    today = time.strftime("%Y-%m-%d")
    spent_prev = backfill_spent_prev()
    budget = budget_left(spent_prev)
    log("run start; today_used=%d spent_by_backfill=%d budget_left=%d" % (used_today(), spent_prev, budget))
    if budget < 1000:
        log("daily budget (after online reserve / cap) exhausted; skip")
        save_state({"updated": time.strftime("%Y-%m-%d %H:%M:%S"), "day": today,
                    "chars_today": spent_prev, "note": "budget exhausted", "today_used": used_today()})
        return 0

    c = S.db()
    try:
        todo = compute_todo(c)
        total = len(todo)
        log("todo=%d" % total)
        if total == 0:
            save_state({"updated": time.strftime("%Y-%m-%d %H:%M:%S"), "day": today,
                        "chars_today": spent_prev, "remaining": 0, "note": "all embedded"})
            return 0

        sent_chars = 0          # 本轮已发字符
        done = 0
        failed = 0
        i = 0
        win = []                # [(ts, chars)] sliding window per minute
        stop_reason = "all_done"

        while i < total:
            # 1) 每日预算（含并发线上消耗，实时读 usage + 回填自身每日累计上限）
            remain = budget_left(spent_prev + sent_chars)
            if remain <= 1000:
                stop_reason = "daily_budget_reached"
                break
            chunk, chars = next_batch(todo, i)
            if chars > remain:
                stop_reason = "daily_budget_reached"
                break

            # 2) 每分钟滑窗节流（请求数 / 字符数）
            while True:
                now = time.time()
                win = [w for w in win if now - w[0] < 60]
                if len(win) < MAX_REQ_PER_MIN and sum(w[1] for w in win) + chars <= MAX_CHARS_PER_MIN:
                    break
                time.sleep(1.0)

            # 3) 发请求（带 429/临时错误重试）
            ok = False
            for attempt in range(5):
                try:
                    vecs = S.embed_texts([t[2] for t in chunk])
                    ok = True
                    break
                except urllib.error.HTTPError as e:
                    body = ""
                    try:
                        body = e.read().decode("utf-8", "replace")[:200]
                    except Exception:
                        pass
                    if e.code == 429 and "daily" in body:
                        log("daily quota hit by gateway at i=%d: %s" % (i, body))
                        stop_reason = "daily_budget_reached"
                        break
                    if e.code == 429:
                        ra = e.headers.get("Retry-After") if e.headers else None
                        wait = int(ra) if (ra and ra.isdigit()) else 5
                        log("rate limited at i=%d, sleep %ss" % (i, wait))
                        time.sleep(min(wait, 30) + 1)
                        continue
                    log("http error i=%d code=%s body=%s" % (i, e.code, body))
                    time.sleep(3)
                except Exception as e:
                    log("embed error i=%d: %s" % (i, e))
                    time.sleep(3)
            if stop_reason == "daily_budget_reached":
                break
            if not ok:
                failed += len(chunk)
                i += len(chunk)
                continue

            # 4) 逐批落库
            for (lv, rid, txt, h), v in zip(chunk, vecs):
                c.execute(
                    "INSERT INTO embeddings(id,level,model,dim,hash,vector,updated_at) VALUES(?,?,?,?,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET level=excluded.level, model=excluded.model, dim=excluded.dim, "
                    "hash=excluded.hash, vector=excluded.vector, updated_at=excluded.updated_at",
                    (rid, lv, S.EMBED_MODEL, S.EMBED_DIM, h, S.pack_vec(v), S.now_ms()))
            c.commit()
            win.append((time.time(), chars))
            done += len(chunk)
            sent_chars += chars
            i += len(chunk)
            save_state({"updated": time.strftime("%Y-%m-%d %H:%M:%S"), "day": today,
                        "chars_today": spent_prev + sent_chars, "todo_at_start": total,
                        "done_this_run": done, "chars_this_run": sent_chars, "in_progress": True})
            if (i // BATCH) % 5 == 0 or i >= total:
                log("progress %d/%d (this run done=%d failed=%d chars=%d)" % (i, total, done, failed, sent_chars))

        left = count_remaining(c)
        st = {
            "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
            "day": today,
            "chars_today": spent_prev + sent_chars,
            "stop_reason": stop_reason,
            "todo_at_start": total,
            "done_this_run": done,
            "failed_this_run": failed,
            "chars_this_run": sent_chars,
            "remaining_after": left,
            "today_used_chars": used_today(),
            "elapsed_sec": round(time.time() - t_start, 1),
        }
        save_state(st)
        log("run end: %s" % json.dumps(st, ensure_ascii=False))
        return 0
    finally:
        c.close()


if __name__ == "__main__":
    sys.exit(main())
