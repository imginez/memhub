#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""memhub 健康周报 v2：读 DB 算 health_report → 本地 md/json → 可选 Trilium 存档 → 明显退化时可选 webhook 提醒。

用法: python3 health_weekly.py [--quiet] [--no-trilium] [--no-notify]
输出: MEMHUB_REPORT_DIR/health-YYYYMMDD.md / .json（默认 server/reports/）
定时: systemd memhub-health-weekly.timer（每周一 09:00）

可选环境变量：
  MEMHUB_TRILIUM_ETAPI / MEMHUB_TRILIUM_TOKEN_FILE / MEMHUB_TRILIUM_PARENT   Trilium 存档
  MEMHUB_WEBHOOK_URL                                                         退化时 POST {"text": ...}
"""
import json, os, sys, time, glob
import urllib.request, urllib.parse

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import server as S

OUTDIR = os.environ.get("MEMHUB_REPORT_DIR", os.path.join(_HERE, "reports"))
TRILIUM = os.environ.get("MEMHUB_TRILIUM_ETAPI", "")
TRILIUM_TOKEN_FILE = os.environ.get("MEMHUB_TRILIUM_TOKEN_FILE", "")
TRILIUM_PARENT = os.environ.get("MEMHUB_TRILIUM_PARENT", "")
TRILIUM_BOOK_TITLE = "memhub 健康周报"
TRILIUM_STATE = os.path.join(OUTDIR, "health_trilium_state.json")
WEBHOOK_URL = os.environ.get("MEMHUB_WEBHOOK_URL", "")


def vector_coverage(c):
    """active 记忆里 (model, dim, hash) 完全匹配的有效向量占比。"""
    have = {}
    for r in c.execute("SELECT id, model, dim, hash FROM embeddings").fetchall():
        have[r["id"]] = (r["model"], r["dim"], r["hash"])
    tot = ok = 0
    miss_by_level = {}
    for lv in S.LEVELS:
        for r in c.execute("SELECT * FROM %s WHERE status='active'" % lv).fetchall():
            txt = S.doc_text(lv, r)
            h = S.doc_hash(lv, txt)
            cur = have.get(r["id"])
            tot += 1
            if cur and cur[0] == S.EMBED_MODEL and cur[1] == S.EMBED_DIM and cur[2] == h:
                ok += 1
            else:
                miss_by_level[lv] = miss_by_level.get(lv, 0) + 1
    return {"active": tot, "embedded": ok, "missing": tot - ok,
            "coverage": round(ok / tot, 4) if tot else 1.0, "missing_by_level": miss_by_level}


def prev_report(today_day):
    """最近一份历史周报（不含今天）。"""
    files = sorted(glob.glob(os.path.join(OUTDIR, "health-*.json")))
    cand = [f for f in files if os.path.basename(f) != "health-%s.json" % today_day]
    if not cand:
        return None
    try:
        with open(cand[-1], encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def detect_degradation(r, cov, prev):
    """明显退化判据（基线：未归集0、孤儿0、stale0、未分类≈2、同义对14、覆盖率≈100%）。"""
    reasons = []
    iss, cats, sets = r["issues"], r["categories"], r["memory_sets"]
    if iss["unassigned_memory_set_total"] > 0:
        reasons.append("未归集记忆集 %d（基线 0）" % iss["unassigned_memory_set_total"])
    if cats["orphan_count"] > 0:
        reasons.append("孤儿类别 %d（基线 0）" % cats["orphan_count"])
    if sets["stale_count"] > 0:
        reasons.append("记忆集简介 stale %d（基线 0）" % sets["stale_count"])
    unc = iss["uncategorized_total"]
    if unc > max(200, iss["active_total"] * 0.05):
        reasons.append("未分类记忆 %d（占 active %.1f%% >5%%）" % (unc, 100.0 * unc / max(1, iss["active_total"])))
    if prev:
        pv = prev.get("vector_coverage") or {}
        pcov = pv.get("coverage")
        if pcov is not None and cov["coverage"] < pcov - 0.05:
            reasons.append("向量覆盖率下降 %.1f%% → %.1f%%" % (pcov * 100, cov["coverage"] * 100))
        pa = (prev.get("issues") or {}).get("active_total") or 0
        if pa and iss["active_total"] < pa * 0.9:
            reasons.append("有效记忆较上周下降 >10%%（%d → %d）" % (pa, iss["active_total"]))
        psyn = (prev.get("categories") or {}).get("synonym_pair_count") or 0
        if psyn and cats["synonym_pair_count"] > max(psyn * 2, psyn + 10):
            reasons.append("同义候选对激增（%d → %d）" % (psyn, cats["synonym_pair_count"]))
        pc = (prev.get("issues") or {}).get("uncategorized_total") or 0
        if iss["uncategorized_total"] > max(pc * 3, 50):
            reasons.append("未分类记忆激增（%d → %d）" % (pc, iss["uncategorized_total"]))
    return reasons


# ---------------- Trilium ----------------
def _etapi(method, path, body=None):
    tok = open(TRILIUM_TOKEN_FILE, encoding="utf-8").read().strip()
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(TRILIUM + path, data=data, method=method,
                                 headers={"Authorization": tok, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read().decode("utf-8")
    return json.loads(raw) if raw.strip() else {}


def _md_to_html(md_lines):
    out = []
    for ln in md_lines:
        s = ln.rstrip("\n")
        if s.startswith("# "):
            out.append("<h1>%s</h1>" % s[2:].strip())
        elif s.startswith("## "):
            out.append("<h2>%s</h2>" % s[3:].strip())
        elif s.startswith("- "):
            out.append("<p>· %s</p>" % s[2:].strip())
        elif not s.strip():
            continue
        else:
            out.append("<p>%s</p>" % s.strip())
    return "\n".join(out)


def trilium_archive(day, title, md_text, quiet=False):
    st = {}
    if os.path.exists(TRILIUM_STATE):
        try:
            st = json.load(open(TRILIUM_STATE, encoding="utf-8"))
        except Exception:
            st = {}
    book_id = st.get("book_id")
    if not book_id:
        res = _etapi("GET", "/notes?search=" + urllib.parse.quote("健康周报"))
        for n in res.get("results", []):
            if n.get("title") == TRILIUM_BOOK_TITLE:
                book_id = n["noteId"]
                break
    if not book_id:
        n = _etapi("POST", "/create-note", {"parentNoteId": TRILIUM_PARENT, "title": TRILIUM_BOOK_TITLE, "type": "book", "content": ""})
        book_id = (n.get("note") or n).get("noteId")
    st["book_id"] = book_id
    # 当天已有就更新，否则新建
    note_id = (st.get("notes") or {}).get(day)
    html = _md_to_html(md_text.splitlines())
    if note_id:
        try:
            _etapi("PUT", "/notes/%s/content" % note_id, {"content": html})
            st.setdefault("notes", {})[day] = note_id
            _etapi("PUT", "/notes/%s" % note_id, {"title": title})
        except Exception:
            note_id = None
    if not note_id:
        n = _etapi("POST", "/create-note", {"parentNoteId": book_id, "title": title, "type": "text", "content": html})
        note_id = (n.get("note") or n).get("noteId")
        st.setdefault("notes", {})[day] = note_id
    st["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(TRILIUM_STATE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    if not quiet:
        print("trilium note:", note_id, "book:", book_id)
    return note_id


# ---------------- webhook ----------------
def notify_webhook(text):
    if not WEBHOOK_URL:
        return
    data = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(WEBHOOK_URL, data=data, method="POST",
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    with urllib.request.urlopen(req, timeout=20) as r:
        r.read()


def main():
    quiet = "--quiet" in sys.argv
    c = S.db()
    try:
        r = S.health_report(c)
        cov = vector_coverage(c)
    finally:
        c.close()
    r["vector_coverage"] = cov
    os.makedirs(OUTDIR, exist_ok=True)
    day = time.strftime("%Y%m%d")
    jpath = os.path.join(OUTDIR, "health-%s.json" % day)
    mpath = os.path.join(OUTDIR, "health-%s.md" % day)
    prev = prev_report(day)
    reasons = detect_degradation(r, cov, prev)
    r["degradation"] = reasons

    with open(jpath, "w", encoding="utf-8") as f:
        json.dump(r, f, ensure_ascii=False, indent=1)
    cats = r["categories"]; sets = r["memory_sets"]; iss = r["issues"]
    lines = []
    lines.append("# memhub 健康周报 %s" % time.strftime("%Y-%m-%d", time.localtime(r["generated_at"] / 1000)))
    lines.append("")
    lines.append("- 有效记忆：%d" % iss["active_total"])
    lines.append("- 未归集记忆集：%d（%s）" % (iss["unassigned_memory_set_total"], "达标" if iss["unassigned_memory_set_total"] == 0 else "需处理"))
    lines.append("- 未分类记忆：%d" % iss["uncategorized_total"])
    lines.append("- 类别：%d 个 live（其中孤儿类别 %d）；同义候选对 %d" % (cats["live"], cats["orphan_count"], cats["synonym_pair_count"]))
    lines.append("- 记忆集：%d 个；简介 stale %d" % (sets["total"], sets["stale_count"]))
    lines.append("- 向量覆盖：%d/%d（%.1f%%），缺向量 %d" % (cov["embedded"], cov["active"], cov["coverage"] * 100, cov["missing"]))
    lines.append("- 退化判定：%s" % ("；".join(reasons) if reasons else "无（正常）"))
    lines.append("")
    lines.append("## 孤儿类别（无人使用 >24h）")
    lines.append(", ".join(cats["orphan"][:20]) if cats["orphan"] else "无")
    lines.append("")
    lines.append("## 同义候选对（建议合并）")
    for a, b in cats.get("synonym_pairs", [])[:15]:
        lines.append("- %s ↔ %s" % (a, b))
    if not cats.get("synonym_pairs"):
        lines.append("无")
    lines.append("")
    lines.append("## 简介 stale 的记忆集")
    for s in sets.get("stale", [])[:15]:
        lines.append("- %s（v%s）" % (s["name"], s["summary_version"]))
    if not sets.get("stale"):
        lines.append("无")
    lines.append("")
    lines.append("## 各层 active / total")
    for lv, v in r["levels"].items():
        lines.append("- %s: %d / %d" % (lv, v["active"], v["total"]))
    md_text = "\n".join(lines)
    with open(mpath, "w", encoding="utf-8") as f:
        f.write(md_text)

    note_id = None
    if "--no-trilium" not in sys.argv and TRILIUM and TRILIUM_TOKEN_FILE and TRILIUM_PARENT:
        try:
            note_id = trilium_archive(day, "memhub 健康周报 %s" % time.strftime("%Y-%m-%d", time.localtime(r["generated_at"] / 1000)), md_text, quiet)
            r["trilium_note_id"] = note_id
            with open(jpath, "w", encoding="utf-8") as f:
                json.dump(r, f, ensure_ascii=False, indent=1)
        except Exception as e:
            sys.stderr.write("trilium archive failed: %s\n" % e)

    if reasons and "--no-notify" not in sys.argv:
        alert = "【memhub 健康周报预警】%s\n%s\n（自动周报，仅退化时发送；详情见 %s）" % (
            time.strftime("%Y-%m-%d"), "\n".join("- " + x for x in reasons), note_id or "-")
        try:
            notify_webhook(alert)
        except Exception as e:
            sys.stderr.write("webhook notify failed: %s\n" % e)

    if not quiet:
        print(md_text)
        print("\nwritten:", mpath, jpath)
        if note_id:
            print("trilium:", note_id)
        print("degraded:", bool(reasons))


if __name__ == "__main__":
    main()
