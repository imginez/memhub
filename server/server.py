#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""memhub v2 —— 统一记忆服务（多智能体共享记忆的权威库）。
- 存储：MEMHUB_DB（默认 server.py 同目录 memhub.db，SQLite）
- 鉴权：Bearer token（每 agent 一个），管理口令做发/换 token 与 vault 加解密
- 监听：MEMHUB_BIND（默认 127.0.0.1:8787）
v2 (2026-12-27) 效率整改：统一 current-state 谓词 / FTS5 二元词索引 / numpy 向量矩阵 /
查询缓存 / 耗时分解 / 意图路由与 RRF / 近重复折叠 / snippet / 游标分页 / 批量检索 /
开放类别注册表 + 别名 / 记忆集与简介 / as_of + known_at 双时间 / timeline / 健康报告。
"""
import base64, difflib, hashlib, hmac, json, os, re, secrets, sqlite3, struct, subprocess, sys, threading, time, urllib.request, uuid
from collections import OrderedDict, defaultdict
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

try:
    import numpy as np
except Exception:
    np = None

_HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("MEMHUB_DB", os.path.join(_HERE, "memhub.db"))
TOKENS = os.environ.get("MEMHUB_TOKENS", os.path.join(_HERE, "tokens.json"))
BIND = [("127.0.0.1", int(os.environ.get("MEMHUB_PORT", "8787")))]
if os.environ.get("MEMHUB_BIND"):
    try:
        BIND = [(x.rsplit(":", 1)[0], int(x.rsplit(":", 1)[1])) for x in os.environ["MEMHUB_BIND"].split(",") if x.strip()]
    except Exception:
        pass
# 向量检索为可选项：MEMHUB_EMBED_URL 留空时服务以纯关键词模式运行
EMBED_URL = os.environ.get("MEMHUB_EMBED_URL", "")
EMBED_MODEL = os.environ.get("MEMHUB_EMBED_MODEL", "embedding-model")
EMBED_DIM = int(os.environ.get("MEMHUB_EMBED_DIM", "2560"))
EMBED_KEYFILE = os.environ.get("MEMHUB_EMBED_KEYFILE", "")
EMBED_TIMEOUT = float(os.environ.get("MEMHUB_EMBED_TIMEOUT", "20"))
EMBED_MAX_CHARS = int(os.environ.get("MEMHUB_EMBED_MAX_CHARS", "3000"))
HYBRID_KW_W = float(os.environ.get("MEMHUB_HYBRID_KW_W", "0.10"))
HYBRID_VEC_W = float(os.environ.get("MEMHUB_HYBRID_VEC_W", "0.90"))
VEC_MIN_COS = float(os.environ.get("MEMHUB_VEC_MIN_COS", "0.20"))
CATEGORY_PROMOTE_USES = int(os.environ.get("MEMHUB_CATEGORY_PROMOTE_USES", "3"))
SEARCH_CACHE_TTL = float(os.environ.get("MEMHUB_SEARCH_CACHE_TTL", "15"))
SET_STALE_DAYS = int(os.environ.get("MEMHUB_SET_STALE_DAYS", "30"))
_embed_key_cache = {"key": None, "mtime": None}
_embed_key_lock = threading.Lock()
LEVELS = ("soul", "user", "project", "fact", "lesson", "topic", "rules", "agent")
# 规则层（rules）写权限席位，默认 lead；可用 MEMHUB_RULE_WRITERS=lead,ops 放开给多个席位
RULE_WRITERS = {x.strip() for x in os.environ.get("MEMHUB_RULE_WRITERS", "lead").split(",") if x.strip()}
# 超级席位：可代他人建事件、改别人的事件、合并类别；可用 MEMHUB_SUPERVISOR 改
SUPERVISOR = os.environ.get("MEMHUB_SUPERVISOR", "lead")
DEFAULT_AGENT = os.environ.get("MEMHUB_DEFAULT_AGENT", "local")
KINDS = ("fact", "event", "decision", "preference", "lesson", "rule", "observation", "task", "status", "note", "profile")
DEFAULT_KIND = {"fact": "fact", "rules": "rule", "lesson": "lesson", "agent": "profile"}
EVENT_STATUSES = ("open", "in_progress", "blocked", "handoff", "done", "cancelled")
COMMON_EXTRA = ["kind", "tags", "valid_at", "invalid_at", "event_id", "categories", "memory_set", "memory_sets", "known_at"]
FIELDS = {
    "agent": ["title", "content", "importance", "keywords", "status", "source_session", "project", "subcategory", "subject", "shared_with"] + COMMON_EXTRA,
    "soul": ["title", "content", "importance", "keywords", "status", "source_session"] + COMMON_EXTRA,
    "user": ["title", "content", "importance", "keywords", "status", "source_session"] + COMMON_EXTRA,
    "project": ["title", "content", "importance", "keywords", "status", "source_session", "project", "subcategory"] + COMMON_EXTRA,
    "fact": ["title", "content", "importance", "keywords", "status", "source_session", "project"] + COMMON_EXTRA,
    "lesson": ["title", "content", "importance", "keywords", "status", "source_session", "corrected", "project"] + COMMON_EXTRA,
    "topic": ["title", "content", "importance", "keywords", "status", "source_session", "goal", "project"] + COMMON_EXTRA,
    "rules": ["title", "content", "importance", "keywords", "status", "source_session", "project"] + COMMON_EXTRA,
}
FTS_VERSION = "2"
_FTS_OK = False
_DB_VERSION = [0]
_RESULT_CACHE = OrderedDict()
_RESULT_CACHE_LOCK = threading.Lock()
_EMBED_CACHE = OrderedDict()
_EMBED_CACHE_LOCK = threading.Lock()
_EMBED_CACHE_MAX = int(os.environ.get("MEMHUB_QUERY_EMBED_CACHE", "512"))
_VEC = {"lock": threading.Lock(), "ready": False, "n": 0, "cap": 0, "ids": [], "id2i": {},
        "meta": [], "mat": None, "norms": None}


def now_ms():
    return int(time.time() * 1000)


def load_cfg():
    with open(TOKENS, encoding="utf-8") as f:
        return json.load(f)


def db():
    c = sqlite3.connect(DB, timeout=20)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=15000")
    return c


def pbkdf2(pw, salt_hex):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt_hex), 200000).hex()


def check_admin(cfg, pw):
    a = cfg.get("admin") or {}
    if not pw or not a.get("salt"):
        return False
    return hmac.compare_digest(pbkdf2(pw, a["salt"]), a["hash"])


def row_dict(r):
    d = dict(r)
    for k in ("keywords", "shared_with", "tags", "supersedes", "categories", "memory_sets"):
        if isinstance(d.get(k), str):
            try:
                d[k] = json.loads(d[k])
            except Exception:
                pass
    return d


def parse_ts(v, default=None):
    if v is None or v == "":
        return default
    if isinstance(v, bool):
        raise ValueError("invalid timestamp")
    if isinstance(v, (int, float)):
        n = int(v)
        return n * 1000 if abs(n) < 100000000000 else n
    s = str(v).strip()
    if re.fullmatch(r"-?\d+", s):
        n = int(s)
        return n * 1000 if abs(n) < 100000000000 else n
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        raise ValueError("invalid timestamp: %r" % (v,))


def norm_tags(v):
    if v is None:
        return "[]"
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except Exception:
            v = [x.strip() for x in v.split(",") if x.strip()]
    if not isinstance(v, list):
        raise ValueError("tags must be an array of strings")
    out = []
    for x in v:
        if not isinstance(x, str):
            raise ValueError("tags must be an array of strings")
        x = x.strip()
        if x and x not in out:
            out.append(x)
    return json.dumps(out, ensure_ascii=False)


def norm_id_list(v):
    if v is None or v == "":
        return []
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except Exception:
            v = [x.strip() for x in v.split(",") if x.strip()]
    if not isinstance(v, list):
        raise ValueError("supersedes must be an array of ids")
    out = []
    for x in v:
        if not isinstance(x, str) or not x.strip():
            raise ValueError("supersedes must be an array of ids")
        x = x.strip()
        if x not in out:
            out.append(x)
    return out


def has_tag(r, tag):
    if not tag:
        return True
    try:
        raw = r["tags"] if "tags" in r.keys() else None
        tags = json.loads(raw or "[]") if isinstance(raw, str) else (raw or [])
    except Exception:
        tags = []
    return tag in tags


def find_memory(c, mid, level=None):
    for lv in ([level] if level in LEVELS else LEVELS):
        r = c.execute(f"SELECT * FROM {lv} WHERE id=?", (mid,)).fetchone()
        if r:
            return lv, r
    return None, None


def event_dict(r):
    d = dict(r)
    for k in ("handoff_chain", "tags"):
        if isinstance(d.get(k), str):
            try:
                d[k] = json.loads(d[k])
            except Exception:
                pass
    return d


def get_event(c, eid):
    r = c.execute("SELECT * FROM events WHERE event_id=?", (eid,)).fetchone()
    return event_dict(r) if r else None


def bump_version():
    _DB_VERSION[0] += 1
    with _RESULT_CACHE_LOCK:
        _RESULT_CACHE.clear()


def terms_of(q):
    t = re.sub(r"[^\w\u4e00-\u9fff]+", " ", (q or "").lower()).split()
    out = []
    for w in t:
        out.append(w)
        if re.search(r"[\u4e00-\u9fff]", w) and len(w) > 1:
            out += [w[i:i + 2] for i in range(len(w) - 1)]
        elif len(w) > 2:
            out += [w[i:i + 2] for i in range(len(w) - 1)]
    seen = []
    for w in out:
        if w and w not in seen:
            seen.append(w)
    return seen[:24]


def query_tokens(q):
    return [t for t in re.findall(r"[0-9A-Za-z_]+|[\u4e00-\u9fff]+", (q or "").lower()) if t]


def _norm_q(s):
    return re.sub(r"[\s\W_]+", "", (s or "").lower())


def _embed_key():
    path = EMBED_KEYFILE
    if not path:
        return os.environ.get("MEMHUB_EMBED_KEY", "")
    with _embed_key_lock:
        st = os.stat(path)
        if _embed_key_cache["key"] is None or _embed_key_cache["mtime"] != st.st_mtime:
            with open(path, encoding="utf-8") as f:
                _embed_key_cache["key"] = f.read().strip()
            _embed_key_cache["mtime"] = st.st_mtime
        return _embed_key_cache["key"]


def embed_texts(texts):
    if not EMBED_URL:
        raise RuntimeError("embedding endpoint is not configured (MEMHUB_EMBED_URL)")
    key = _embed_key()
    data = json.dumps({"model": EMBED_MODEL, "input": texts}).encode("utf-8")
    req = urllib.request.Request(EMBED_URL, data=data, headers={
        "Authorization": "Bearer " + key, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=EMBED_TIMEOUT) as resp:
        obj = json.loads(resp.read().decode("utf-8"))
    items = sorted(obj.get("data") or [], key=lambda d: d.get("index", 0))
    vecs = [d["embedding"] for d in items]
    if len(vecs) != len(texts) or any(len(v) != EMBED_DIM for v in vecs):
        raise ValueError("embedding shape mismatch: got %d vectors" % len(vecs))
    return vecs


def cached_query_embed(q):
    key = (q or "").strip()
    with _EMBED_CACHE_LOCK:
        v = _EMBED_CACHE.get(key)
        if v is not None:
            _EMBED_CACHE.move_to_end(key)
            return v
    v = embed_texts([key])[0]
    with _EMBED_CACHE_LOCK:
        _EMBED_CACHE[key] = v
        _EMBED_CACHE.move_to_end(key)
        while len(_EMBED_CACHE) > _EMBED_CACHE_MAX:
            _EMBED_CACHE.popitem(last=False)
    return v


def pack_vec(v):
    return struct.pack("<%df" % len(v), *v)


def unpack_vec(b):
    return struct.unpack("<%df" % (len(b) // 4), b)


def doc_text(lv, r):
    try:
        kws = json.loads(r["keywords"] or "[]")
        kws = " ".join(x for x in kws if isinstance(x, str)) if isinstance(kws, list) else str(kws)
    except Exception:
        kws = r["keywords"] or ""
    parts = [r["title"] or "", r["content"] or "", kws]
    txt = " \n".join(p for p in parts if p).strip()
    return txt[:EMBED_MAX_CHARS]


def doc_hash(lv, txt):
    return hashlib.sha1((lv + "\n" + txt).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- vector index
def _vec_meta_from_row(lv, r):
    d = dict(r) if not isinstance(r, dict) else r
    return {"id": d.get("id"), "level": lv, "status": d.get("status"), "project": d.get("project"),
            "kind": d.get("kind"), "agent_id": d.get("agent_id"), "subject": d.get("subject"),
            "subcategory": d.get("subcategory"), "valid_at": d.get("valid_at"), "invalid_at": d.get("invalid_at"),
            "expired_at": d.get("expired_at"), "created_at": d.get("created_at"),
            "updated_at": d.get("updated_at"), "event_id": d.get("event_id"), "tags": d.get("tags"),
            "categories": d.get("categories"), "memory_set": d.get("memory_set"),
            "memory_sets": d.get("memory_sets"), "known_at": d.get("known_at")}


def vec_index_upsert(lv, r, vec):
    if np is None:
        return
    with _VEC["lock"]:
        if not _VEC["ready"]:
            return
        v = np.asarray(vec, dtype=np.float32)
        if v.shape[0] != EMBED_DIM:
            return
        i = _VEC["id2i"].get(r["id"])
        if i is not None:
            _VEC["mat"][i] = v
            nm = float(np.linalg.norm(v)) or 1e-9
            _VEC["norms"][i] = nm
            _VEC["meta"][i] = _vec_meta_from_row(lv, r)
            return
        n = _VEC["n"]
        if n >= _VEC["cap"]:
            newcap = max(1024, _VEC["cap"] * 2)
            newmat = np.zeros((newcap, EMBED_DIM), dtype=np.float32)
            newmat[:n] = _VEC["mat"][:n]
            newnorms = np.ones(newcap, dtype=np.float32)
            newnorms[:n] = _VEC["norms"][:n]
            _VEC["mat"] = newmat
            _VEC["norms"] = newnorms
            _VEC["cap"] = newcap
        _VEC["mat"][n] = v
        _VEC["norms"][n] = float(np.linalg.norm(v)) or 1e-9
        _VEC["ids"].append(r["id"])
        _VEC["id2i"][r["id"]] = n
        _VEC["meta"].append(_vec_meta_from_row(lv, r))
        _VEC["n"] = n + 1


def vec_index_refresh(c, lv, rid):
    if np is None:
        return
    with _VEC["lock"]:
        if not _VEC["ready"]:
            return
        i = _VEC["id2i"].get(rid)
        if i is None:
            return
        r = c.execute(f"SELECT * FROM {lv} WHERE id=?", (rid,)).fetchone()
        if r:
            _VEC["meta"][i] = _vec_meta_from_row(lv, r)


def vec_index_build(c):
    global _VEC
    if np is None:
        return False
    metas, vecs = [], []
    for lv in LEVELS:
        cols = {x[1] for x in c.execute(f"PRAGMA table_info({lv})").fetchall()}
        fields = ["id", "status", "project", "kind", "agent_id", "subject", "subcategory", "valid_at", "invalid_at",
                  "expired_at", "created_at", "updated_at", "event_id", "tags", "categories", "memory_set",
                  "memory_sets", "known_at"]
        sel = ",".join(("t." + x) if x in cols else ("NULL AS " + x) for x in fields)
        q = ("SELECT %s, e.vector AS _vec FROM %s t JOIN embeddings e ON e.id=t.id WHERE e.model=? AND e.dim=?" % (sel, lv))
        for r in c.execute(q, (EMBED_MODEL, EMBED_DIM)):
            b = r["_vec"]
            if b is None or len(b) != EMBED_DIM * 4:
                continue
            v = np.frombuffer(b, dtype="<f4").astype(np.float32)
            d = {k: r[k] for k in r.keys() if k != "_vec"}
            d["level"] = lv
            metas.append(d)
            vecs.append(v)
    n = len(vecs)
    cap = max(1024, n + n // 4 + 256)
    mat = np.zeros((cap, EMBED_DIM), dtype=np.float32)
    if n:
        mat[:n] = np.stack(vecs)
    norms = np.ones(cap, dtype=np.float32)
    if n:
        nm = np.linalg.norm(mat[:n], axis=1)
        nm[nm == 0] = 1e-9
        norms[:n] = nm
    id2i = {m["id"]: i for i, m in enumerate(metas)}
    with _VEC["lock"]:
        _VEC = {"lock": _VEC["lock"], "ready": True, "n": n, "cap": cap, "ids": [m["id"] for m in metas],
                "id2i": id2i, "meta": metas, "mat": mat, "norms": norms}
    sys.stderr.write("vec index built: %d rows\n" % n)
    return True


def ensure_embedding(c, lv, r, force=False):
    try:
        txt = doc_text(lv, r)
        h = doc_hash(lv, txt)
        if not force:
            old = c.execute("SELECT hash, model, dim FROM embeddings WHERE id=?", (r["id"],)).fetchone()
            if old and old["hash"] == h and old["model"] == EMBED_MODEL and old["dim"] == EMBED_DIM:
                return True
        v = embed_texts([txt])[0]
        c.execute("INSERT INTO embeddings(id,level,model,dim,hash,vector,updated_at) VALUES(?,?,?,?,?,?,?) "
                  "ON CONFLICT(id) DO UPDATE SET level=excluded.level, model=excluded.model, dim=excluded.dim, "
                  "hash=excluded.hash, vector=excluded.vector, updated_at=excluded.updated_at",
                  (r["id"], lv, EMBED_MODEL, EMBED_DIM, h, pack_vec(v), now_ms()))
        c.commit()
        vec_index_upsert(lv, r, v)
        return True
    except Exception as e:
        sys.stderr.write("embed failed id=%s lv=%s: %s\n" % (r["id"], lv, e))
        return False


# ---------------------------------------------------------------- FTS helpers
def gram_text(*parts):
    raw = " ".join(p for p in parts if p).lower()
    out = []
    for run in re.findall(r"[\u4e00-\u9fff]+", raw):
        if len(run) == 1:
            out.append(run)
        else:
            out += [run[i:i + 2] for i in range(len(run) - 1)]
    out += re.findall(r"[a-z0-9_]{2,}", raw)
    return " ".join(dict.fromkeys(out))


def fts_expr(q):
    groups = []
    for tok in query_tokens(q):
        if re.search(r"[\u4e00-\u9fff]", tok):
            if len(tok) < 2:
                continue
            bgs = [tok[i:i + 2] for i in range(len(tok) - 1)]
            groups.append("(" + " AND ".join('"%s"' % b for b in bgs) + ")")
        else:
            if len(tok) < 2:
                continue
            groups.append(tok + "*")
    if not groups:
        return None
    return " OR ".join(groups)


def fts_upsert(c, lv, rid, title, content, keywords):
    if not _FTS_OK:
        return
    try:
        c.execute("DELETE FROM mem_fts WHERE memory_id=? AND level=?", (rid, lv))
        c.execute("INSERT INTO mem_fts(memory_id,level,grams) VALUES(?,?,?)",
                  (rid, lv, gram_text(title or "", (content or "")[:2000], keywords or "")))
    except Exception as e:
        sys.stderr.write("fts upsert failed: %s\n" % e)


def fts_set_upsert(c, r):
    if not _FTS_OK:
        return
    try:
        c.execute("DELETE FROM memory_set_fts WHERE set_id=?", (r["id"],))
        c.execute("INSERT INTO memory_set_fts(set_id,name,summary) VALUES(?,?,?)",
                  (r["id"], r["name"] or "", r["summary"] or ""))
    except Exception as e:
        sys.stderr.write("set fts upsert failed: %s\n" % e)


def rebuild_fts(c):
    c.execute("DELETE FROM mem_fts")
    for lv in LEVELS:
        for r in c.execute(f"SELECT id,title,content,keywords FROM {lv}"):
            c.execute("INSERT INTO mem_fts(memory_id,level,grams) VALUES(?,?,?)",
                      (r["id"], lv, gram_text(r["title"] or "", (r["content"] or "")[:2000], r["keywords"] or "")))
    c.execute("DELETE FROM memory_set_fts")
    for r in c.execute("SELECT id,name,summary FROM memory_sets"):
        c.execute("INSERT INTO memory_set_fts(set_id,name,summary) VALUES(?,?,?)", (r["id"], r["name"], r["summary"]))


# ---------------------------------------------------------------- filters
def current_validity_cond(alias, as_of, include_historical, now):
    p = (alias + ".") if alias else ""
    cond, args = [], []
    if as_of is not None:
        cond.append("(" + p + "valid_at IS NULL OR " + p + "valid_at <= ?)")
        args.append(as_of)
        cond.append("(" + p + "invalid_at IS NULL OR " + p + "invalid_at > ?)")
        args.append(as_of)
    elif not include_historical:
        cond.append("(" + p + "valid_at IS NULL OR " + p + "valid_at <= ?)")
        args.append(now)
        cond.append("(" + p + "invalid_at IS NULL OR " + p + "invalid_at > ?)")
        args.append(now)
        cond.append("(" + p + "expired_at IS NULL OR " + p + "expired_at > ?)")
        args.append(now)
    return cond, args


def _search_filters(lv, project, status, include_all, agent, subject, subcategory, kind, event_id, as_of,
                    include_historical, alias="", known_at=None, category=None, memory_set=None, now=None):
    p = (alias + ".") if alias else ""
    cond = []
    args = []
    has_project = lv not in ("soul", "user")
    if project and not has_project:
        return None, None
    if status and status != "all" and not include_all:
        cond.append(p + "status = ?")
        args.append(status)
    if project:
        cond.append("(" + p + "project LIKE ? OR " + p + "project = '全局' OR " + p + "project IS NULL OR " + p + "project = '')")
        args.append("%" + project + "%")
    if agent and agent != "*":
        if lv not in ("soul", "user"):
            cond.append(p + "agent_id = ?")
            args.append(agent)
    if lv == "agent" and subject:
        cond.append(p + "subject = ?")
        args.append(subject)
    if lv == "agent" and subcategory:
        cond.append(p + "subcategory = ?")
        args.append(subcategory)
    if kind:
        cond.append(p + "kind = ?")
        args.append(kind)
    if event_id:
        cond.append(p + "event_id = ?")
        args.append(event_id)
    if known_at is not None:
        cond.append("COALESCE(" + p + "known_at, " + p + "created_at) <= ?")
        args.append(known_at)
    if category:
        cond.append("EXISTS (SELECT 1 FROM memory_categories mc WHERE mc.memory_id = " + p + "id AND mc.level = '%s' AND mc.category = ?)" % lv)
        args.append(category)
    if memory_set:
        cond.append("EXISTS (SELECT 1 FROM memory_set_members mm WHERE mm.memory_id = " + p + "id AND mm.level = '%s' AND mm.set_id = ?)" % lv)
        args.append(memory_set)
    if now is None:
        now = now_ms()
    vc, va = current_validity_cond(alias, as_of, include_historical, now)
    cond += vc
    args += va
    return cond, args


def _vec_mask_ok(m, levels, project, status, include_all, agent, subject, subcategory, kind, event_id,
                 as_of, include_historical, known_at, now):
    if m["level"] not in levels:
        return False
    if status and status != "all" and not include_all and m["status"] != status:
        return False
    if project:
        pj = m.get("project") or ""
        if project not in pj and pj not in ("全局", ""):
            return False
    if agent and agent != "*" and m["level"] not in ("soul", "user"):
        if m.get("agent_id") != agent:
            return False
    if m["level"] == "agent":
        if subject and m.get("subject") != subject:
            return False
        if subcategory and m.get("subcategory") != subcategory:
            return False
    if kind and m.get("kind") != kind:
        return False
    if event_id and m.get("event_id") != event_id:
        return False
    if known_at is not None:
        kn = m.get("known_at") or m.get("created_at") or 0
        if kn > known_at:
            return False
    if as_of is not None:
        va, ia = m.get("valid_at"), m.get("invalid_at")
        if va is not None and va > as_of:
            return False
        if ia is not None and ia <= as_of:
            return False
    elif not include_historical:
        if m.get("status") != "active":
            return False
        va, ia, ea = m.get("valid_at"), m.get("invalid_at"), m.get("expired_at")
        if va is not None and va > now:
            return False
        if ia is not None and ia <= now:
            return False
        if ea is not None and ea <= now:
            return False
    return True


def vec_candidates(qvec, levels, filters, top=260):
    if np is None:
        return []
    with _VEC["lock"]:
        if not _VEC["ready"] or _VEC["n"] == 0:
            return []
        n = _VEC["n"]
        metas = _VEC["meta"][:n]
        mat = _VEC["mat"][:n]
        norms = _VEC["norms"][:n]
    qv = np.asarray(qvec, dtype=np.float32)
    qn = float(np.linalg.norm(qv)) or 1e-9
    now = now_ms()
    mask = np.zeros(n, dtype=bool)
    for i, m in enumerate(metas):
        if m is None:
            continue
        if _vec_mask_ok(m, levels, filters.get("project"), filters.get("status"), filters.get("include_all"),
                        filters.get("agent"), filters.get("subject"), filters.get("subcategory"),
                        filters.get("kind"), filters.get("event_id"), filters.get("as_of"),
                        filters.get("include_historical"), filters.get("known_at"), now):
            mask[i] = True
    if not mask.any():
        return []
    sims = (mat @ qv) / (norms * qn)
    sims[~mask] = -2.0
    top = min(top, int(mask.sum()))
    idx = np.argpartition(-sims, top - 1)[:top]
    idx = idx[np.argsort(-sims[idx])]
    out = []
    for i in idx:
        s = float(sims[i])
        if s < VEC_MIN_COS:
            break
        m = metas[int(i)]
        out.append((m["level"], m["id"], s))
    return out


def fetch_filtered(c, pairs, **filters):
    by_lv = defaultdict(list)
    for lv, rid in pairs:
        if lv in LEVELS:
            by_lv[lv].append(rid)
    out = []
    now = now_ms()
    for lv, ids in by_lv.items():
        cond, args = _search_filters(lv, filters.get("project"), filters.get("status"), filters.get("include_all"),
                                     filters.get("agent"), filters.get("subject"), filters.get("subcategory"),
                                     filters.get("kind"), filters.get("event_id"), filters.get("as_of"),
                                     filters.get("include_historical"), known_at=filters.get("known_at"),
                                     category=filters.get("category"), memory_set=filters.get("memory_set"), now=now)
        if cond is None:
            continue
        ids = list(dict.fromkeys(ids))
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            cond2 = cond + ["id IN (%s)" % ",".join("?" * len(chunk))]
            rows = c.execute(f"SELECT * FROM {lv} WHERE " + " AND ".join(cond2), args + chunk).fetchall()
            for r in rows:
                out.append((lv, r))
    return out


# ---------------------------------------------------------------- intent
def classify_intent(q):
    q = q or ""
    if re.search(r'"[^"]+"|“[^”]+”', q) or re.search(r"\b[\w\-]+\.(py|js|ts|md|json|txt|docx?|xlsx?|pdf|exe|zip|png|jpg)\b", q, re.I) \
            or re.fullmatch(r"[mM][0-9a-f]{16,}", q.strip()):
        return "exact"
    if re.search(r"以前|之前|原来|历史|过去|当时|曾经|旧版|最开始", q):
        return "history"
    if re.search(r"怎么|如何|做法|步骤|方法|流程|踩坑|教训|为什么", q):
        return "howto"
    if re.search(r"偏好|喜欢|不喜欢|不要|习惯|口味|要求|规矩", q):
        return "preference"
    if re.search(r"原话|说过|引用", q):
        return "quote"
    if re.search(r"现在|当前|状态|进度|最新|还在|是否|有没有|进行到", q):
        return "state"
    return "general"


INTENT_WEIGHTS = {
    "general": (0.55, 0.30, 0.15),
    "howto": (0.45, 0.35, 0.20),
    "state": (0.50, 0.30, 0.20),
    "preference": (0.50, 0.35, 0.15),
    "history": (0.50, 0.35, 0.15),
    "quote": (0.45, 0.35, 0.20),
    "exact": (0.40, 0.40, 0.20),
}
INTENT_RECENCY = {"general": 0.02, "howto": 0.02, "state": 0.08, "preference": 0.02, "history": 0.0, "quote": 0.0, "exact": 0.0}


def _encode_cursor(offset):
    return base64.urlsafe_b64encode(json.dumps({"o": int(offset)}).encode()).decode()


def _decode_cursor(cur):
    try:
        obj = json.loads(base64.urlsafe_b64decode(cur.encode()).decode())
        return max(0, int(obj.get("o", 0)))
    except Exception:
        return 0


def _norm_text_for_dup(s):
    return re.sub(r"[\s\W_]+", "", (s or "").lower())


def _bigrams(s):
    return {s[i:i + 2] for i in range(len(s) - 1)} if len(s) > 2 else {s}


def _is_near_duplicate(sig, prev_sigs):
    if not sig or len(sig) < 20:
        return False
    a = _bigrams(sig)
    if not a:
        return False
    for b in prev_sigs[-120:]:
        if not b:
            continue
        inter = len(a & b)
        union = len(a | b)
        if union and inter / union >= 0.9:
            return True
    return False


def _kw_score(r, terms):
    content = r["content"] or ""
    ttl = r["title"] or ""
    kw = r["keywords"] or ""
    hay = (content + " " + ttl).lower()
    kws = kw.lower()
    score = 0.0
    for t in terms:
        if t in hay:
            score += 3.0 if len(t) > 2 else 1.6
            score += min(hay.count(t), 4) * 0.4
        if t in kws:
            score += 2.4
    return score


def _like_pat(t):
    return "%" + t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


# ---------------------------------------------------------------- categories
def norm_cat_name(s):
    s = (s or "").strip().replace("＼", "/").replace("\\", "/").replace("／", "/")
    s = re.sub(r"\s*/\s*", "/", s)
    s = re.sub(r"\s+", " ", s)
    parts = [p.strip() for p in s.split("/") if p.strip()]
    return "/".join(parts)


def _category_find(c, name):
    key = name.lower()
    for r in c.execute("SELECT * FROM categories WHERE status != 'merged'").fetchall():
        if (r["name"] or "").lower() == key:
            return r
    return None


def _category_all_names(c):
    return [r["name"] for r in c.execute("SELECT name FROM categories WHERE status != 'merged'").fetchall()]


def ensure_category(c, raw, actor, force_new=False, now=None):
    now = now or now_ms()
    name = norm_cat_name(raw)
    if not name:
        raise ValueError("empty category name")
    key = name.lower()
    if not force_new:
        al = c.execute("SELECT canonical FROM category_aliases WHERE alias=?", (key,)).fetchone()
        if al:
            row = _category_find(c, al["canonical"])
            if row:
                return {"input": raw, "name": row["name"], "action": "alias", "status": row["status"], "created": False}
    parent = None
    if "/" in name:
        pname = name.rsplit("/", 1)[0]
        parent = ensure_category(c, pname, actor, False, now)["name"]
    row = _category_find(c, name)
    if row and not force_new:
        return {"input": raw, "name": row["name"], "action": "existing", "status": row["status"], "created": False}
    if row:
        return {"input": raw, "name": row["name"], "action": "existing", "status": row["status"], "created": False}
    c.execute("INSERT INTO categories(name,parent,status,usage_count,created_by,created_at,updated_at) VALUES(?,?,?,0,?,?,?)",
              (name, parent, "provisional", actor, now, now))
    return {"input": raw, "name": name, "action": "created", "status": "provisional", "created": True}


def refresh_category_usage(c, names):
    now = now_ms()
    for n in names:
        if not n:
            continue
        cnt = c.execute("SELECT count(*) FROM memory_categories WHERE category=?", (n,)).fetchone()[0]
        row = c.execute("SELECT status FROM categories WHERE name=?", (n,)).fetchone()
        if not row:
            continue
        new_status = row["status"]
        if row["status"] == "provisional" and cnt >= CATEGORY_PROMOTE_USES:
            new_status = "official"
        c.execute("UPDATE categories SET usage_count=?, status=?, updated_at=? WHERE name=?", (cnt, new_status, now, n))


def category_suggestions(c, text, limit=3):
    t = (text or "").lower()
    if not t.strip():
        return []
    scored = []
    for r in c.execute("SELECT name FROM categories WHERE status != 'merged'").fetchall():
        name = r["name"] or ""
        parts = [p.lower() for p in name.split("/") if p]
        s = 0
        for p in parts:
            if len(p) >= 2 and p in t:
                s += 100 + len(p)
            elif len(p) == 1 and p in t:
                s += 10
        if s > 0:
            scored.append((s, name))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [n for _, n in scored[:limit]]


def fuzzy_category_candidates(c, name, limit=3):
    names = _category_all_names(c)
    cands = []
    for n in names:
        r = difflib.SequenceMatcher(None, name.lower(), n.lower()).ratio()
        if r >= 0.7:
            cands.append((r, n))
    cands.sort(reverse=True)
    out = [n for _, n in cands[:limit] if n.lower() != name.lower()]
    return out


def attach_categories(c, lv, rid, raw_list, actor, force_new=False):
    receipts = []
    names = []
    now = now_ms()
    for item in raw_list:
        if isinstance(item, dict):
            nm = item.get("name")
            fn = bool(item.get("force_new")) or force_new
        else:
            nm = item
            fn = force_new
        if not isinstance(nm, str) or not nm.strip():
            continue
        r = ensure_category(c, nm, actor, force_new=fn, now=now)
        r["suggestions"] = fuzzy_category_candidates(c, r["name"])
        if r["name"] not in names:
            names.append(r["name"])
        receipts.append(r)
    old = [x["category"] for x in c.execute("SELECT category FROM memory_categories WHERE memory_id=? AND level=?", (rid, lv)).fetchall()]
    c.execute("DELETE FROM memory_categories WHERE memory_id=? AND level=?", (rid, lv))
    for n in names:
        c.execute("INSERT OR IGNORE INTO memory_categories(memory_id,level,category,assigned_by,assigned_at) VALUES(?,?,?,?,?)",
                  (rid, lv, n, actor, now))
    c.execute(f"UPDATE {lv} SET categories=? WHERE id=?", (json.dumps(names, ensure_ascii=False), rid))
    refresh_category_usage(c, list(set(old + names)))
    return names, receipts


def merge_categories(c, source, target, actor):
    src = _category_find(c, norm_cat_name(source))
    dst = _category_find(c, norm_cat_name(target))
    if not src:
        raise ApiError(404, "source category not found")
    if not dst:
        raise ApiError(404, "target category not found")
    if src["name"] == dst["name"]:
        raise ApiError(400, "source and target are the same")
    now = now_ms()
    moved = 0
    mems = c.execute("SELECT memory_id, level FROM memory_categories WHERE category=?", (src["name"],)).fetchall()
    for m in mems:
        mid, mlv = m["memory_id"], m["level"]
        try:
            row = c.execute(f"SELECT categories FROM {mlv} WHERE id=?", (mid,)).fetchone()
            if row:
                cats = json.loads(row["categories"] or "[]")
                cats = [dst["name"] if x == src["name"] else x for x in cats]
                cats = list(dict.fromkeys(cats))
                c.execute(f"UPDATE {mlv} SET categories=? WHERE id=?", (json.dumps(cats, ensure_ascii=False), mid))
                c.execute("INSERT OR IGNORE INTO memory_categories(memory_id,level,category,assigned_by,assigned_at) VALUES(?,?,?,?,?)",
                          (mid, mlv, dst["name"], actor, now))
                c.execute("DELETE FROM memory_categories WHERE memory_id=? AND level=? AND category=?", (mid, mlv, src["name"]))
                moved += 1
        except Exception as e:
            sys.stderr.write("merge category row failed %s: %s\n" % (mid, e))
    c.execute("UPDATE categories SET status='merged', updated_at=? WHERE name=?", (now, src["name"]))
    c.execute("INSERT INTO category_aliases(alias,canonical,created_by,created_at) VALUES(?,?,?,?) "
              "ON CONFLICT(alias) DO UPDATE SET canonical=excluded.canonical, created_by=excluded.created_by, created_at=excluded.created_at",
              (src["name"].lower(), dst["name"], actor, now))
    refresh_category_usage(c, [dst["name"]])
    return {"merged": src["name"], "into": dst["name"], "moved": moved}


# ---------------------------------------------------------------- memory sets
def set_summary_validate(summary):
    if not isinstance(summary, str):
        raise ValueError("summary is required (100-300 chars, one paragraph)")
    s = summary.strip()
    if len(s) < 100 or len(s) > 300:
        raise ValueError("summary must be 100-300 chars (got %d)" % len(s))
    return s


def memory_set_dict(r, c=None):
    d = dict(r)
    if c is not None:
        d["member_count"] = c.execute("SELECT count(*) FROM memory_set_members WHERE set_id=?", (d["id"],)).fetchone()[0]
    return d


def get_memory_set(c, sid):
    r = c.execute("SELECT * FROM memory_sets WHERE id=?", (sid,)).fetchone()
    return memory_set_dict(r, c) if r else None


def find_memory_set(c, ref):
    if not isinstance(ref, str) or not ref.strip():
        return None
    ref = ref.strip()
    r = c.execute("SELECT * FROM memory_sets WHERE id=?", (ref,)).fetchone()
    if r:
        return r
    for x in c.execute("SELECT * FROM memory_sets").fetchall():
        if (x["name"] or "").lower() == ref.lower():
            return x
    return None


def create_memory_set(c, actor, body):
    name = (body.get("name") or "").strip() if isinstance(body.get("name"), str) else ""
    if not name:
        raise ApiError(400, "name required")
    if c.execute("SELECT 1 FROM memory_sets WHERE lower(name)=lower(?)", (name,)).fetchone():
        raise ApiError(409, "memory_set name exists: " + name)
    summary = set_summary_validate(body.get("summary"))
    now = now_ms()
    sid = (body.get("id") or ("ms" + uuid.uuid4().hex[:14])).strip()
    if not re.match(r"^[\w.\-:]{1,80}$", sid):
        raise ApiError(400, "bad memory_set id")
    c.execute("INSERT INTO memory_sets(id,name,summary,summary_version,status,created_by,created_at,updated_at,summary_updated_at) "
              "VALUES(?,?,?,?,?,?,?,?,?)",
              (sid, name, summary, 1, "active", actor, now, now, now))
    r = c.execute("SELECT * FROM memory_sets WHERE id=?", (sid,)).fetchone()
    fts_set_upsert(c, r)
    c.commit()
    return get_memory_set(c, sid)


def update_memory_set(c, actor, body):
    ref = body.get("id") or body.get("name")
    r = find_memory_set(c, ref if isinstance(ref, str) else "")
    if not r:
        raise ApiError(404, "memory_set not found")
    sets, args = [], []
    now = now_ms()
    if "name" in body:
        nm = (body.get("name") or "").strip()
        if not nm:
            raise ApiError(400, "name must be non-empty")
        if c.execute("SELECT 1 FROM memory_sets WHERE lower(name)=lower(?) AND id<>?", (nm, r["id"])).fetchone():
            raise ApiError(409, "memory_set name exists")
        sets.append("name=?"); args.append(nm)
    if "summary" in body:
        sm = set_summary_validate(body.get("summary"))
        sets.append("summary=?"); args.append(sm)
        sets.append("summary_version=summary_version+1")
        sets.append("summary_updated_at=?"); args.append(now)
    if "status" in body:
        st = body.get("status")
        if st not in ("active", "provisional", "stale", "archived"):
            raise ApiError(400, "bad status")
        sets.append("status=?"); args.append(st)
    if not sets:
        raise ApiError(400, "nothing to update")
    sets.append("updated_at=?"); args.append(now)
    args.append(r["id"])
    c.execute("UPDATE memory_sets SET " + ",".join(sets) + " WHERE id=?", args)
    nr = c.execute("SELECT * FROM memory_sets WHERE id=?", (r["id"],)).fetchone()
    fts_set_upsert(c, nr)
    c.commit()
    return get_memory_set(c, r["id"])


def resolve_set_ref(c, ref, actor):
    if isinstance(ref, dict):
        name = (ref.get("name") or "").strip() if isinstance(ref.get("name"), str) else ""
        if name:
            ex = find_memory_set(c, name)
            if ex:
                return ex["id"]
        if ref.get("id"):
            ex = find_memory_set(c, ref["id"])
            if ex:
                return ex["id"]
        created = create_memory_set(c, actor, ref)
        return created["id"]
    if isinstance(ref, str) and ref.strip():
        r = find_memory_set(c, ref)
        if r:
            return r["id"]
        raise ApiError(400, "memory_set not found: " + ref)
    return None


def set_membership(c, lv, rid, primary, related, actor):
    now = now_ms()
    if related is None:
        try:
            cur = c.execute(f"SELECT memory_sets FROM {lv} WHERE id=?", (rid,)).fetchone()
            related = json.loads((cur["memory_sets"] if cur else None) or "[]")
        except Exception:
            related = []
    c.execute("DELETE FROM memory_set_members WHERE memory_id=? AND level=? AND role='primary'", (rid, lv))
    if primary:
        c.execute("INSERT OR IGNORE INTO memory_set_members(memory_id,level,set_id,role,assigned_by,assigned_at) VALUES(?,?,?,?,?,?)",
                  (rid, lv, primary, "primary", actor, now))
    if related is not None:
        c.execute("DELETE FROM memory_set_members WHERE memory_id=? AND level=? AND role='related'", (rid, lv))
        for sid in related:
            if sid and sid != primary:
                c.execute("INSERT OR IGNORE INTO memory_set_members(memory_id,level,set_id,role,assigned_by,assigned_at) VALUES(?,?,?,?,?,?)",
                          (rid, lv, sid, "related", actor, now))
    c.execute(f"UPDATE {lv} SET memory_set=?, memory_sets=? WHERE id=?",
              (primary, json.dumps(related if related is not None else [], ensure_ascii=False), rid))


def resolve_category_filter(c, v):
    if not v:
        return v
    name = norm_cat_name(v)
    r = _category_find(c, name)
    if r:
        return r["name"]
    al = c.execute("SELECT canonical FROM category_aliases WHERE alias=?", (name.lower(),)).fetchone()
    return al["canonical"] if al else name


def clean_project(p):
    p = (p or "").strip()
    return re.split(r"[,，;；]", p)[0].strip()


def default_set_for_project(c, project):
    p = clean_project(project)
    if not p:
        return None
    for nm in ("项目集·" + p, "项目集·零散项目（<3条）"):
        r = c.execute("SELECT id FROM memory_sets WHERE name=?", (nm,)).fetchone()
        if r:
            return r["id"]
        r = find_memory_set(c, nm)
        if r:
            return r["id"]
    return None


def resolve_set_filter(c, v):
    if not v:
        return v
    r = find_memory_set(c, v)
    return r["id"] if r else v


def _score_set(r, terms):
    hay = ((r["name"] or "") + " " + (r["summary"] or "")).lower()
    sc = 0.0
    for t in terms:
        if t in hay:
            sc += (3.0 if len(t) > 2 else 1.6) + min(hay.count(t), 4) * 0.4
    return sc


def search_sets(c, q, k=10):
    k = max(1, min(int(k or 10), 50))
    terms = terms_of(q)
    rows = c.execute("SELECT * FROM memory_sets WHERE status != 'archived'").fetchall()
    out = []
    for r in rows:
        sc = _score_set(r, terms) if terms else 1.0
        if terms and sc <= 0:
            continue
        d = memory_set_dict(r, c)
        d["score"] = round(sc, 3)
        out.append(d)
    out.sort(key=lambda x: (-x["score"], -(x["updated_at"] or 0)))
    return out[:k]


# ---------------------------------------------------------------- search
def search(c, q, k=10, level=None, project=None, status="active", include_all=False, agent=None, mode="hybrid",
           subject=None, subcategory=None, kind=None, tag=None, event_id=None, as_of=None, include_historical=False,
           known_at=None, category=None, memory_set=None, offset=0, cursor=None, snippet=False, explain=False,
           include_sets=False):
    t_start = time.perf_counter()
    timings = {}
    k = max(1, min(int(k or 10), 200))
    if cursor:
        offset = _decode_cursor(cursor)
    offset = max(0, int(offset or 0))
    qtext = (q or "").strip()
    intent = classify_intent(qtext)
    if intent == "history" and as_of is None:
        include_historical = True
    now = now_ms()

    cache_key = None
    if not cursor and SEARCH_CACHE_TTL > 0:
        cache_key = json.dumps([_DB_VERSION[0], qtext, k, level, project, status, include_all, agent, mode, subject,
                                subcategory, kind, tag, event_id, as_of, include_historical, known_at, category,
                                memory_set, offset, snippet, explain, include_sets], ensure_ascii=False, default=str)
        with _RESULT_CACHE_LOCK:
            hit = _RESULT_CACHE.get(cache_key)
            if hit and hit[0] > time.time():
                _RESULT_CACHE.move_to_end(cache_key)
                res = dict(hit[1])
                res["_cached"] = True
                return res

    levels = [x for x in (level or "").split(",") if x in LEVELS] or list(LEVELS)
    terms = terms_of(qtext)
    filters = {"project": project, "status": status, "include_all": include_all, "agent": agent,
               "subject": subject, "subcategory": subcategory, "kind": kind, "event_id": event_id,
               "as_of": as_of, "include_historical": include_historical, "known_at": known_at,
               "category": category, "memory_set": memory_set}

    # ---- FTS
    qvec = None
    fts_map = {}
    fts_total = 0
    cand_pairs = []
    if qtext and _FTS_OK:
        te = time.perf_counter()
        expr = fts_expr(qtext)
        if expr:
            try:
                frows = c.execute("SELECT memory_id, level, bm25(mem_fts) AS b FROM mem_fts WHERE mem_fts MATCH ? ORDER BY b LIMIT 800",
                                  (expr,)).fetchall()
                fts_total = len(frows)
                for i, fr in enumerate(frows):
                    key = (fr["level"], fr["memory_id"])
                    fts_map[key] = float(fr["b"] or 0.0)
                    cand_pairs.append(key)
            except Exception as e:
                sys.stderr.write("fts query failed: %s\n" % e)
        # LIKE fallback for 1-char tokens / FTS miss
        if not cand_pairs:
            short_terms = [t for t in query_tokens(qtext) if len(t) <= 2]
            for st in short_terms[:3]:
                pat = _like_pat(st)
                for lv in levels:
                    try:
                        lrows = c.execute(f"SELECT id FROM {lv} WHERE title LIKE ? ESCAPE '\\' OR content LIKE ? ESCAPE '\\' OR keywords LIKE ? ESCAPE '\\' LIMIT 300",
                                          (pat, pat, pat)).fetchall()
                        for lr in lrows:
                            cand_pairs.append((lv, lr["id"]))
                    except Exception:
                        pass
        timings["fts_ms"] = round((time.perf_counter() - te) * 1000, 1)

    # ---- exact-title fast path: skip the ~300ms remote query embedding when a title directly matches
    exact_title_pairs = []
    if qtext and len(qtext) >= 4 and mode != "keyword":
        pat = _like_pat(qtext.lower())
        for lv in levels:
            try:
                for pr in c.execute(f"SELECT id FROM {lv} WHERE lower(title) LIKE ? ESCAPE '\\' LIMIT 20", (pat,)).fetchall():
                    exact_title_pairs.append((lv, pr["id"]))
            except Exception:
                pass
    if exact_title_pairs:
        qvec = None
        cand_pairs = exact_title_pairs + cand_pairs
        timings["fast_path"] = "title_exact"

    # ---- query embedding (skipped on exact-title fast path)
    if qvec is None and qtext and mode != "keyword" and np is not None and not exact_title_pairs:
        te = time.perf_counter()
        try:
            qvec = cached_query_embed(qtext)
        except Exception as e:
            sys.stderr.write("query embed failed, fallback keyword: %s\n" % e)
            qvec = None
        timings["embed_ms"] = round((time.perf_counter() - te) * 1000, 1)

    # ---- vector
    vec_map = {}
    if qvec is not None:
        te = time.perf_counter()
        try:
            vc = vec_candidates(qvec, levels, filters, top=260)
            for lv, rid, cos in vc:
                vec_map[(lv, rid)] = cos
                cand_pairs.append((lv, rid))
        except Exception as e:
            sys.stderr.write("vector recall failed, keyword only: %s\n" % e)
        timings["vector_ms"] = round((time.perf_counter() - te) * 1000, 1)

    if not qtext:
        # list newest matching rows (no query)
        for lv in levels:
            cond, args = _search_filters(lv, project, status, include_all, agent, subject, subcategory, kind, event_id,
                                         as_of, include_historical, known_at=known_at, category=category,
                                         memory_set=memory_set, now=now)
            if cond is None:
                continue
            where = " WHERE " + " AND ".join(cond) if cond else ""
            for r in c.execute(f"SELECT id FROM {lv}{where} ORDER BY updated_at DESC LIMIT 200", args).fetchall():
                cand_pairs.append((lv, r["id"]))
    cand_pairs = list(dict.fromkeys(cand_pairs))
    if len(cand_pairs) > 1500:
        cand_pairs = cand_pairs[:1500]

    # ---- hydrate filtered candidates
    te = time.perf_counter()
    rows = fetch_filtered(c, cand_pairs, now=now, **filters)
    if tag:
        rows = [(lv, r) for lv, r in rows if has_tag(r, tag)]
    timings["hydrate_ms"] = round((time.perf_counter() - te) * 1000, 1)

    # ---- score
    te = time.perf_counter()
    qn = _norm_q(qtext)
    qtokens = query_tokens(qtext)
    quoted = re.findall(r'"([^"]+)"|“([^”]+)”', qtext)
    quoted = [a or b for a, b in quoted]
    wv, wk, wf = INTENT_WEIGHTS.get(intent, INTENT_WEIGHTS["general"])
    if qvec is None:
        wk2, wf2 = 0.75, 0.25
        wv = 0.0
    else:
        wk2, wf2 = wk, wf

    # keyword scores
    kws = {}
    for lv, r in rows:
        kws[(lv, r["id"])] = _kw_score(r, terms) if terms else 1.0
    max_kw = max(kws.values(), default=0.0)
    fts_vals = list(fts_map.values())
    fts_best, fts_worst = (min(fts_vals), max(fts_vals)) if fts_vals else (0.0, 0.0)

    ranked = []
    for lv, r in rows:
        key = (lv, r["id"])
        kw = kws.get(key, 0.0)
        nkw = (kw / max_kw) if max_kw > 0 else 0.0
        cos = vec_map.get(key)
        fts_b = fts_map.get(key)
        if fts_b is not None and fts_worst > fts_best:
            fts_norm = 1.0 - (fts_b - fts_best) / (fts_worst - fts_best)
        elif fts_b is not None:
            fts_norm = 0.9
        else:
            fts_norm = 0.0
        base = 0.0
        if qvec is not None and cos is not None:
            base = wv * max(cos, 0.0) + wk2 * nkw + wf2 * fts_norm
        elif qvec is not None:
            base = wk2 * 0.6 * nkw + wf2 * 0.6 * fts_norm
        else:
            base = wk2 * nkw + wf2 * fts_norm
        boosts = {}
        title = (r["title"] or "")
        content = (r["content"] or "")
        tn = _norm_q(title)
        if qn and len(qn) >= 2:
            if tn and qn in tn:
                boosts["title_exact"] = 0.6
            elif qtext.lower() in content.lower():
                boosts["content_exact"] = 0.25
        if qtokens:
            tl = title.lower()
            cov = sum(1 for t in qtokens if t in tl) / len(qtokens)
            if cov > 0:
                boosts["title_cov"] = round(0.25 * cov, 3)
        if quoted:
            for ph in quoted:
                pl = ph.lower()
                if pl in title.lower() or pl in content.lower():
                    boosts["quote"] = max(boosts.get("quote", 0), 0.5)
        if intent in ("exact", "quote") and qtokens:
            hl = (title + " " + content).lower()
            hits = sum(1 for t in qtokens if t in hl)
            if hits == len(qtokens):
                boosts["term_all"] = 0.15
        m_id = qtext.strip()
        if re.fullmatch(r"[mM][0-9a-f]{16,}", m_id) and r["id"].lower() == m_id.lower():
            boosts["id_exact"] = 2.0
        if re.search(r"\.(py|js|ts|md|json|txt|docx?|xlsx?|pdf|exe|zip|png|jpg)\b", qtext, re.I):
            fn = re.search(r"[\w.\-]+\.(?:py|js|ts|md|json|txt|docx?|xlsx?|pdf|exe|zip|png|jpg)", qtext, re.I)
            if fn and (fn.group(0).lower() in title.lower() or fn.group(0).lower() in content.lower()):
                boosts["filename"] = 0.4
        imp = r["importance"] or 1
        boosts["importance"] = round(imp * 0.02, 3)
        rec_w = INTENT_RECENCY.get(intent, 0.02)
        if rec_w > 0 and r["updated_at"]:
            age_days = max(0.0, (now - r["updated_at"]) / 86400000.0)
            boosts["recency"] = round(rec_w * pow(2.718281828, -age_days / 60.0), 4)
        kd = r["kind"] or ""
        if intent == "howto" and kd in ("lesson", "rule"):
            boosts["kind_intent"] = 0.08
        elif intent == "state" and kd in ("status", "task", "event"):
            boosts["kind_intent"] = 0.06
        elif intent == "preference" and kd in ("preference", "rule"):
            boosts["kind_intent"] = 0.08
        final = base + sum(boosts.values())
        ranked.append({"lv": lv, "r": r, "score": final, "base": base, "nkw": nkw, "cos": cos,
                       "fts_norm": fts_norm, "boosts": boosts})
    ranked.sort(key=lambda x: (-x["score"], -(x["r"]["updated_at"] or 0)))

    # ---- dedupe by id + near dup
    seen_ids = set()
    seen_sigs = []
    deduped = []
    dup_dropped = 0
    need = offset + k
    more = False
    for idx, item in enumerate(ranked):
        rid = item["r"]["id"]
        if rid in seen_ids:
            continue
        sig = _norm_text_for_dup((item["r"]["title"] or "") + (item["r"]["content"] or ""))
        if _is_near_duplicate(sig, seen_sigs):
            dup_dropped += 1
            continue
        seen_ids.add(rid)
        seen_sigs.append(_bigrams(sig))
        deduped.append(item)
        if len(deduped) >= need:
            more = idx < len(ranked) - 1
            break
    timings["rank_ms"] = round((time.perf_counter() - te) * 1000, 1)

    total = len(deduped) if not more else None
    page = deduped[offset:offset + k]
    out = []
    for item in page:
        d = row_dict(item["r"])
        d["level"] = item["lv"]
        d["_score"] = round(item["score"], 4)
        d["_kw_norm"] = round(item["nkw"], 3)
        d["_cos"] = round(item["cos"], 3) if item["cos"] is not None else None
        if explain:
            d["_rank"] = {"base": round(item["base"], 4), "nkw": round(item["nkw"], 3),
                          "cos": round(item["cos"], 4) if item["cos"] is not None else None,
                          "fts": round(item["fts_norm"], 3), "boosts": item["boosts"]}
        if snippet:
            content = d.get("content") or ""
            sn = re.sub(r"\s+", " ", content)[:240]
            d = {"id": d.get("id"), "level": d.get("level"), "title": d.get("title"), "snippet": sn,
                 "project": d.get("project"), "kind": d.get("kind"), "importance": d.get("importance"),
                 "updated_at": d.get("updated_at"), "valid_at": d.get("valid_at"),
                 "categories": d.get("categories") if isinstance(d.get("categories"), list) else [],
                 "memory_set": d.get("memory_set"), "tags": d.get("tags") if isinstance(d.get("tags"), list) else [],
                 "_score": d.get("_score"), "_cos": d.get("_cos"), "_kw_norm": d.get("_kw_norm")}
        out.append(d)

    # ---- set summaries (deduped at transport level)
    set_summaries = {}
    sids = sorted({d.get("memory_set") for d in out if d.get("memory_set")})
    if sids:
        qmarks = ",".join("?" * len(sids))
        for sr in c.execute(f"SELECT * FROM memory_sets WHERE id IN ({qmarks})", sids).fetchall():
            set_summaries[sr["id"]] = {"id": sr["id"], "name": sr["name"], "summary": sr["summary"],
                                      "summary_version": sr["summary_version"], "status": sr["status"]}
    set_hits = []
    if include_sets and qtext:
        set_hits = search_sets(c, qtext, k=5)
    next_cursor = _encode_cursor(offset + k) if more else None
    timings["total_ms"] = round((time.perf_counter() - t_start) * 1000, 1)

    result = {"rows": out, "timings_ms": timings, "intent": intent, "set_summaries": set_summaries,
              "set_hits": set_hits, "next_cursor": next_cursor, "total_deduped": total,
              "candidates": len(cand_pairs), "dup_dropped": dup_dropped,
              "weights": {"vec": wv, "kw": wk2, "fts": wf2}}
    if cache_key:
        with _RESULT_CACHE_LOCK:
            _RESULT_CACHE[cache_key] = (time.time() + SEARCH_CACHE_TTL, result)
            _RESULT_CACHE.move_to_end(cache_key)
            while len(_RESULT_CACHE) > 256:
                _RESULT_CACHE.popitem(last=False)
    return result


def inject_bundle(c, agent=None):
    out = {"soul": [], "user": [], "rules": []}
    now = now_ms()
    cond, args = None, None
    for lv in out:
        rows = c.execute(
            f"SELECT * FROM {lv} WHERE status='active' AND (valid_at IS NULL OR valid_at<=?) AND (invalid_at IS NULL OR invalid_at>?) AND (expired_at IS NULL OR expired_at>?) "
            "ORDER BY importance DESC, updated_at DESC", (now, now, now)).fetchall()
        for r in rows:
            d = row_dict(r)
            d["level"] = lv
            out[lv].append(d)
    return out


def next_id():
    return "m" + uuid.uuid4().hex[:24]


class ApiError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def to_text(v):
    if v is None:
        return None
    if isinstance(v, str):
        return v
    return json.dumps(v, ensure_ascii=False)


def create_event(c, agent, body):
    title = (body.get("title") or "").strip() if isinstance(body.get("title"), str) else ""
    project = (body.get("project") or "").strip() if isinstance(body.get("project"), str) else ""
    if not title or not project:
        raise ApiError(400, "title and project are required")
    status = body.get("status") or "open"
    if status not in EVENT_STATUSES:
        raise ApiError(400, "invalid status; one of " + "/".join(EVENT_STATUSES))
    owner = body.get("current_owner") or agent
    if owner != agent and agent != SUPERVISOR:
        raise ApiError(403, "only the supervisor seat can create an event for another owner")
    eid = (body.get("event_id") or ("ev" + uuid.uuid4().hex[:16])).strip()
    if not re.match(r"^[\w.\-:]{1,80}$", eid):
        raise ApiError(400, "bad event_id")
    if c.execute("SELECT 1 FROM events WHERE event_id=?", (eid,)).fetchone():
        raise ApiError(409, "event exists")
    now = now_ms()
    closed = now if status in ("done", "cancelled") else None
    c.execute("INSERT INTO events(event_id,project,title,status,current_owner,revision,handoff_chain,evidence,kind,tags,created_by,created_at,updated_at,closed_at) "
              "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (eid, project, title, status, owner, 1, "[]", to_text(body.get("evidence")),
               "event", norm_tags(body.get("tags")), agent, now, now, closed))
    c.commit()
    bump_version()
    return get_event(c, eid)


def update_event(c, agent, body):
    eid = body.get("event_id") or body.get("id") or ""
    ev = get_event(c, eid)
    if not ev:
        raise ApiError(404, "event not found")
    if agent != ev.get("current_owner") and agent != SUPERVISOR:
        raise ApiError(403, "only current owner or the supervisor seat can update this event")
    now = now_ms()
    fields = {}
    if "title" in body:
        t = (body.get("title") or "").strip() if isinstance(body.get("title"), str) else ""
        if not t:
            raise ApiError(400, "title must be non-empty")
        if t != ev.get("title"):
            fields["title"] = t
    if "project" in body:
        p = (body.get("project") or "").strip() if isinstance(body.get("project"), str) else ""
        if not p:
            raise ApiError(400, "project must be non-empty")
        if p != ev.get("project"):
            fields["project"] = p
    if "evidence" in body:
        evd = to_text(body.get("evidence"))
        if evd != ev.get("evidence"):
            fields["evidence"] = evd
    if "tags" in body:
        fields["tags"] = norm_tags(body.get("tags"))
    status_in = body.get("status")
    if status_in is not None and status_in not in EVENT_STATUSES:
        raise ApiError(400, "invalid status; one of " + "/".join(EVENT_STATUSES))
    new_status = status_in if status_in is not None else ev.get("status")
    handoff_chain = list(ev.get("handoff_chain") or [])
    owner = ev.get("current_owner")
    handoff_to = body.get("handoff_to")
    direct_owner = body.get("current_owner")
    if handoff_to is not None and direct_owner is not None and handoff_to != direct_owner:
        raise ApiError(400, "handoff_to and current_owner disagree")
    new_owner = handoff_to if handoff_to is not None else direct_owner
    if new_owner is not None:
        if not isinstance(new_owner, str) or not new_owner.strip():
            raise ApiError(400, "current_owner must be non-empty")
        new_owner = new_owner.strip()
        if new_owner != owner:
            handoff_chain.append({"from": owner, "to": new_owner, "at": now,
                                  "note": body.get("handoff_note") or body.get("note") or ""})
            fields["current_owner"] = new_owner
            fields["handoff_chain"] = json.dumps(handoff_chain, ensure_ascii=False)
            owner = new_owner
            if status_in is None and ev.get("status") not in ("done", "cancelled"):
                new_status = "handoff"
    if new_status != ev.get("status"):
        fields["status"] = new_status
        if new_status in ("done", "cancelled"):
            fields["closed_at"] = ev.get("closed_at") or now
        else:
            fields["closed_at"] = None
    if not fields:
        raise ApiError(400, "nothing to update")
    rev = int(ev.get("revision") or 0) + 1
    fields["revision"] = rev
    fields["updated_at"] = now
    cols = list(fields.keys())
    c.execute("UPDATE events SET " + ",".join(k + "=?" for k in cols) + " WHERE event_id=?", [fields[k] for k in cols] + [eid])
    marker = "event:%s@r%d" % (eid, rev)
    superseded = []
    for lv in LEVELS:
        rows = c.execute(f"SELECT id FROM {lv} WHERE event_id=? AND kind='status' AND status='active'", (eid,)).fetchall()
        if rows:
            c.execute(f"UPDATE {lv} SET status='superseded', superseded_by=?, invalid_at=COALESCE(invalid_at, ?), expired_at=COALESCE(expired_at, ?) "
                      "WHERE event_id=? AND kind='status' AND status='active'", (marker, now, now, eid))
            superseded += [{"level": lv, "id": r["id"]} for r in rows]
    c.commit()
    bump_version()
    return get_event(c, eid), superseded


def event_status_memories(c, eid, limit=30):
    rows = []
    for lv in LEVELS:
        for r in c.execute(f"SELECT * FROM {lv} WHERE event_id=? AND kind='status' ORDER BY updated_at DESC LIMIT ?", (eid, limit)).fetchall():
            d = row_dict(r)
            d["level"] = lv
            rows.append(d)
    rows.sort(key=lambda x: -(x.get("updated_at") or 0))
    return rows[:limit]


def vault_put(c, name, value, pw):
    salt = os.urandom(16)
    iv = os.urandom(16)
    key = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 200000, 64)
    enc_key, mac_key = key[:32], key[32:]
    p = subprocess.run(["openssl", "enc", "-aes-256-cbc", "-K", enc_key.hex(), "-iv", iv.hex(), "-nosalt"],
                       input=value.encode(), capture_output=True, check=True)
    ct = p.stdout
    tag = hmac.new(mac_key, salt + iv + ct, hashlib.sha256).digest()
    blob = base64.b64encode(salt + iv + tag + ct).decode()
    c.execute("CREATE TABLE IF NOT EXISTS vault(name TEXT PRIMARY KEY, blob TEXT, updated_at INTEGER)")
    c.execute("INSERT INTO vault(name,blob,updated_at) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET blob=excluded.blob, updated_at=excluded.updated_at", (name, blob, now_ms()))
    c.commit()


def vault_get(c, name, pw):
    r = c.execute("SELECT blob FROM vault WHERE name=?", (name,)).fetchone()
    if not r:
        return None
    raw = base64.b64decode(r[0])
    salt, iv, tag, ct = raw[:16], raw[16:32], raw[32:64], raw[64:]
    key = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 200000, 64)
    enc_key, mac_key = key[:32], key[32:]
    if not hmac.compare_digest(hmac.new(mac_key, salt + iv + ct, hashlib.sha256).digest(), tag):
        raise ValueError("bad passphrase")
    p = subprocess.run(["openssl", "enc", "-d", "-aes-256-cbc", "-K", enc_key.hex(), "-iv", iv.hex(), "-nosalt"],
                       input=ct, capture_output=True, check=True)
    return p.stdout.decode("utf-8", "replace")


# ---------------------------------------------------------------- timeline / health
def memory_timeline(c, mid):
    lv0, row0 = find_memory(c, mid)
    if not row0:
        return None
    nodes = []
    seen = set()

    def node(d, lv):
        return {"id": d["id"], "level": lv, "title": d.get("title"),
                "content_preview": re.sub(r"\s+", " ", (d.get("content") or ""))[:200],
                "status": d.get("status"), "kind": d.get("kind"),
                "valid_at": d.get("valid_at"), "invalid_at": d.get("invalid_at"),
                "expired_at": d.get("expired_at"), "known_at": d.get("known_at"),
                "created_at": d.get("created_at"), "updated_at": d.get("updated_at"),
                "supersedes": d.get("supersedes"), "superseded_by": d.get("superseded_by"),
                "event_id": d.get("event_id"), "project": d.get("project")}

    # backwards
    cur_lv, cur_row = lv0, row0
    while True:
        d = row_dict(cur_row)
        if d["id"] not in seen:
            seen.add(d["id"])
            nodes.append(node(d, cur_lv))
        supers = d.get("supersedes") or []
        if isinstance(supers, str):
            try:
                supers = json.loads(supers)
            except Exception:
                supers = []
        nxt = None
        for s in supers:
            plv, prow = find_memory(c, s)
            if prow and prow["id"] not in seen:
                nxt = (plv, prow)
                break
        if not nxt:
            break
        cur_lv, cur_row = nxt
    # forwards
    cur_lv, cur_row = lv0, row0
    while True:
        d = dict(cur_row)
        sb = d.get("superseded_by")
        nxt = None
        if sb:
            plv, prow = find_memory(c, sb)
            if prow and prow["id"] not in seen:
                nxt = (plv, prow)
        if not nxt:
            # search rows whose supersedes contains this id
            for lv in LEVELS:
                for r in c.execute(f"SELECT * FROM {lv} WHERE supersedes LIKE ?", ("%" + d["id"] + "%",)).fetchall():
                    try:
                        ss = json.loads(r["supersedes"] or "[]")
                    except Exception:
                        ss = []
                    if d["id"] in ss and r["id"] not in seen:
                        nxt = (lv, r)
                        break
                if nxt:
                    break
        if not nxt:
            break
        cur_lv, cur_row = nxt
        dd = row_dict(cur_row)
        if dd["id"] not in seen:
            seen.add(dd["id"])
            nodes.append(node(dd, cur_lv))
    nodes.sort(key=lambda x: (x.get("valid_at") or x.get("created_at") or 0, x.get("created_at") or 0))
    return nodes


def timeline_range(c, project, frm, to, limit, levels):
    limit = max(1, min(int(limit or 50), 200))
    out = []
    for lv in levels:
        cond, args = [], []
        if project:
            cond.append("(project LIKE ? OR project='全局' OR project IS NULL OR project='')")
            args.append("%" + project + "%")
        if frm is not None:
            cond.append("COALESCE(valid_at, created_at) >= ?")
            args.append(frm)
        if to is not None:
            cond.append("COALESCE(valid_at, created_at) <= ?")
            args.append(to)
        where = (" WHERE " + " AND ".join(cond)) if cond else ""
        try:
            for r in c.execute(f"SELECT * FROM {lv}{where} ORDER BY COALESCE(valid_at, created_at) DESC LIMIT ?", args + [limit]).fetchall():
                d = row_dict(r)
                d["level"] = lv
                out.append(d)
        except Exception:
            pass
    out.sort(key=lambda x: -(x.get("valid_at") or x.get("created_at") or 0))
    return out[:limit]


def health_report(c):
    now = now_ms()
    report = {"generated_at": now, "levels": {}, "categories": {}, "memory_sets": {}, "issues": {}}
    active_total = 0
    for lv in LEVELS:
        tot = c.execute(f"SELECT count(*) FROM {lv}").fetchone()[0]
        act = c.execute(f"SELECT count(*) FROM {lv} WHERE status='active' AND (valid_at IS NULL OR valid_at<=?) AND (invalid_at IS NULL OR invalid_at>?) AND (expired_at IS NULL OR expired_at>?)",
                        (now, now, now)).fetchone()[0]
        report["levels"][lv] = {"total": tot, "active": act}
        active_total += act
    cats = c.execute("SELECT * FROM categories").fetchall()
    merged = [x["name"] for x in cats if x["status"] == "merged"]
    live = [x for x in cats if x["status"] != "merged"]
    orphan = [x["name"] for x in live if (x["usage_count"] or 0) == 0 and (now - (x["created_at"] or now)) > 86400000]
    def _is_hierarchy(x, y):
        xl, yl = (x or "").lower(), (y or "").lower()
        return xl.startswith(yl + "/") or yl.startswith(xl + "/")
    star = [(a["name"], b["name"]) for i, a in enumerate(live) for b in live[i + 1:]
            if not _is_hierarchy(a["name"], b["name"]) and (
                difflib.SequenceMatcher(None, a["name"].lower(), b["name"].lower()).ratio() >= 0.8
                or (a["name"] and b["name"] and (a["name"] in b["name"] or b["name"] in a["name"])))]
    report["categories"] = {"total": len(cats), "live": len(live), "merged": len(merged),
                            "orphan": orphan[:30], "orphan_count": len(orphan),
                            "synonym_pairs": star[:20], "synonym_pair_count": len(star)}
    sets = c.execute("SELECT * FROM memory_sets").fetchall()
    stale_thresh = now - SET_STALE_DAYS * 86400000
    stale = []
    for s in sets:
        if s["status"] == "archived":
            continue
        if s["status"] == "stale" or (s["summary_updated_at"] or 0) < stale_thresh:
            stale.append({"id": s["id"], "name": s["name"], "summary_version": s["summary_version"],
                          "summary_updated_at": s["summary_updated_at"]})
    report["memory_sets"] = {"total": len(sets), "stale": stale[:30], "stale_count": len(stale)}
    unassigned = {}
    uncat = {}
    for lv in LEVELS:
        unassigned[lv] = c.execute(f"SELECT count(*) FROM {lv} WHERE status='active' AND (valid_at IS NULL OR valid_at<=?) AND (invalid_at IS NULL OR invalid_at>?) AND (expired_at IS NULL OR expired_at>?) AND (memory_set IS NULL OR memory_set='')",
                                   (now, now, now)).fetchone()[0]
        uncat[lv] = c.execute(f"SELECT count(*) FROM {lv} WHERE status='active' AND (valid_at IS NULL OR valid_at<=?) AND (invalid_at IS NULL OR invalid_at>?) AND (expired_at IS NULL OR expired_at>?) AND (categories IS NULL OR categories='' OR categories='[]')",
                              (now, now, now)).fetchone()[0]
    report["issues"] = {"unassigned_memory_set": unassigned, "unassigned_memory_set_total": sum(unassigned.values()),
                        "uncategorized": uncat, "uncategorized_total": sum(uncat.values()),
                        "active_total": active_total}
    return report


# ---------------------------------------------------------------- HTTP
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        sys.stderr.write("%s %s\n" % (datetime.now().isoformat(timespec="seconds"), fmt % a))

    def _send(self, code, obj):
        if code >= 400 and isinstance(obj, dict):
            obj = dict(obj)
            obj.setdefault("hint", "请查看使用规则")
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def _auth(self, cfg):
        h = self.headers.get("Authorization") or ""
        m = re.match(r"Bearer\s+(.+)", h)
        if m:
            for agent, tok in (cfg.get("tokens") or {}).items():
                if hmac.compare_digest(m.group(1).strip(), tok):
                    return agent
        return None

    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        path = u.path
        if path == "/health":
            try:
                c = db()
                n = sum(c.execute(f"SELECT count(*) FROM {lv}").fetchone()[0] for lv in LEVELS)
                ne = c.execute("SELECT count(*) FROM events").fetchone()[0]
                c.close()
                return self._send(200, {"ok": True, "entries": n, "events": ne, "version": "2",
                                        "fts": _FTS_OK, "vec": bool(_VEC.get("ready")), "numpy": np is not None})
            except Exception as e:
                return self._send(500, {"ok": False, "error": str(e)})
        cfg = load_cfg()
        agent = self._auth(cfg)
        if not agent:
            return self._send(401, {"error": "unauthorized"})
        c = db()
        try:
            if path == "/v1/stats":
                now = now_ms()
                per = {lv: c.execute(f"SELECT count(*) FROM {lv} WHERE status='active' AND (valid_at IS NULL OR valid_at<=?) AND (invalid_at IS NULL OR invalid_at>?) AND (expired_at IS NULL OR expired_at>?)",
                                     (now, now, now)).fetchone()[0] for lv in LEVELS}
                tot = sum(c.execute(f"SELECT count(*) FROM {lv}").fetchone()[0] for lv in LEVELS)
                try:
                    emb = c.execute("SELECT count(*) FROM embeddings WHERE model=? AND dim=?", (EMBED_MODEL, EMBED_DIM)).fetchone()[0]
                except Exception:
                    emb = 0
                ev_total = c.execute("SELECT count(*) FROM events").fetchone()[0]
                ev_open = c.execute("SELECT count(*) FROM events WHERE status NOT IN ('done','cancelled')").fetchone()[0]
                cats = c.execute("SELECT count(*) FROM categories WHERE status != 'merged'").fetchone()[0]
                sets = c.execute("SELECT count(*) FROM memory_sets").fetchone()[0]
                return self._send(200, {"agent": agent, "total": tot, "active": per, "embedded": emb, "embed_model": EMBED_MODEL,
                                        "db": DB, "rules_writable": agent in RULE_WRITERS, "events": ev_total,
                                        "events_open": ev_open, "categories": cats, "memory_sets": sets})
            if path == "/v1/read":
                lid = (qs.get("id") or [""])[0]
                lv = (qs.get("level") or [""])[0]
                for x in ([lv] if lv in LEVELS else LEVELS):
                    r = c.execute(f"SELECT * FROM {x} WHERE id = ?", (lid,)).fetchone()
                    if r:
                        d = row_dict(r); d["level"] = x
                        c.execute(f"UPDATE {x} SET last_accessed_at=?, hit_count=COALESCE(hit_count,0)+1 WHERE id=?", (now_ms(), lid))
                        c.commit()
                        return self._send(200, d)
                return self._send(404, {"error": "not found"})
            if path == "/v1/project":
                name = (qs.get("name") or [""])[0]
                rows = c.execute("SELECT * FROM project WHERE project LIKE ? AND status='active' ORDER BY subcategory, updated_at DESC", ("%" + name + "%",)).fetchall()
                return self._send(200, {"project": name, "rows": [row_dict(r) for r in rows]})
            if path == "/v1/inject":
                return self._send(200, inject_bundle(c, agent))
            if path == "/v1/event":
                eid = (qs.get("id") or [""])[0]
                if not eid:
                    return self._send(400, {"error": "id required"})
                ev = get_event(c, eid)
                if not ev:
                    return self._send(404, {"error": "event not found"})
                return self._send(200, {"event": ev, "status_memories": event_status_memories(c, eid)})
            if path == "/v1/events":
                w, args = [], []
                for col, key in (("project", "project"), ("status", "status"), ("current_owner", "owner")):
                    v = (qs.get(key) or [""])[0].strip()
                    if v:
                        w.append(col + "=?")
                        args.append(v)
                try:
                    lim = max(1, min(int((qs.get("limit") or ["50"])[0]), 100))
                except Exception:
                    lim = 50
                sql = "SELECT * FROM events" + (" WHERE " + " AND ".join(w) if w else "") + " ORDER BY updated_at DESC LIMIT ?"
                rows = c.execute(sql, args + [lim]).fetchall()
                return self._send(200, {"rows": [event_dict(r) for r in rows]})
            if path == "/v1/vault/get":
                name = (qs.get("name") or [""])[0]
                pw = self.headers.get("X-Vault-Pass") or ""
                try:
                    v = vault_get(c, name, pw)
                except ValueError:
                    return self._send(403, {"error": "bad passphrase"})
                if v is None:
                    return self._send(404, {"error": "not found"})
                return self._send(200, {"name": name, "value": v})
            if path == "/v1/categories":
                rows = c.execute("SELECT * FROM categories ORDER BY status, usage_count DESC, name").fetchall()
                aliases = c.execute("SELECT * FROM category_aliases ORDER BY alias").fetchall()
                return self._send(200, {"categories": [dict(r) for r in rows], "aliases": [dict(r) for r in aliases]})
            if path == "/v1/memory_sets":
                rows = c.execute("SELECT * FROM memory_sets ORDER BY updated_at DESC").fetchall()
                out = [memory_set_dict(r, c) for r in rows]
                return self._send(200, {"memory_sets": out})
            if path == "/v1/memory_set":
                ref = (qs.get("id") or qs.get("name") or [""])[0]
                r = find_memory_set(c, ref)
                if not r:
                    return self._send(404, {"error": "memory_set not found"})
                d = memory_set_dict(r, c)
                mems = []
                for mm in c.execute("SELECT * FROM memory_set_members WHERE set_id=? ORDER BY assigned_at DESC LIMIT 200", (r["id"],)).fetchall():
                    lv = mm["level"]
                    if lv not in LEVELS:
                        continue
                    t = c.execute(f"SELECT id,title,content,project,kind,status,updated_at FROM {lv} WHERE id=?", (mm["memory_id"],)).fetchone()
                    if t:
                        mems.append({"id": t["id"], "level": lv, "title": t["title"], "project": t["project"],
                                     "kind": t["kind"], "status": t["status"], "role": mm["role"],
                                     "content_preview": re.sub(r"\s+", " ", (t["content"] or ""))[:160]})
                d["members"] = mems
                return self._send(200, d)
            if path == "/v1/timeline":
                mid = (qs.get("memory_id") or qs.get("id") or [""])[0]
                if mid:
                    nodes = memory_timeline(c, mid)
                    if nodes is None:
                        return self._send(404, {"error": "not found"})
                    return self._send(200, {"memory_id": mid, "timeline": nodes})
                project = (qs.get("project") or [""])[0]
                frm = parse_ts((qs.get("from") or [""])[0]) if qs.get("from") else None
                to = parse_ts((qs.get("to") or [""])[0]) if qs.get("to") else None
                try:
                    lim = int((qs.get("limit") or ["50"])[0])
                except Exception:
                    lim = 50
                lv = (qs.get("level") or [""])[0]
                levels = [x for x in lv.split(",") if x in LEVELS] or list(LEVELS)
                rows = timeline_range(c, project, frm, to, lim, levels)
                return self._send(200, {"timeline": [row_dict(r) for r in rows]})
            if path == "/v1/health/report":
                return self._send(200, health_report(c))
            return self._send(404, {"error": "no such endpoint"})
        except Exception as e:
            return self._send(500, {"error": str(e)})
        finally:
            c.close()

    def do_POST(self):
        u = urlparse(self.path)
        path = u.path
        body = self._body()
        cfg = load_cfg()
        agent = self._auth(cfg)
        if not agent:
            return self._send(401, {"error": "unauthorized"})
        c = db()
        try:
            if path in ("/v1/remember", "/v1/update") and body.get("level") == "rules" and agent not in RULE_WRITERS:
                return self._send(403, {"error": "rules_readonly", "readonly": True,
                                        "message": "rules layer is read-only for this agent; only a rules-writer seat (MEMHUB_RULE_WRITERS) can modify it"})
            if path == "/v1/search":
                def getts(k):
                    v = body.get(k)
                    return parse_ts(v) if v not in (None, "") else None
                res = search(c, body.get("query", ""), body.get("k", body.get("limit", 10)), body.get("level"),
                             body.get("project"), body.get("status", "active"), bool(body.get("include_all")),
                             agent=body.get("agent"), mode=body.get("mode", "hybrid"),
                             subject=body.get("subject"), subcategory=body.get("subcategory"),
                             kind=body.get("kind"), tag=body.get("tag"), event_id=body.get("event_id"),
                             as_of=getts("as_of"), include_historical=bool(body.get("include_historical")),
                             known_at=getts("known_at"), category=resolve_category_filter(c, body.get("category")),
                             memory_set=resolve_set_filter(c, body.get("memory_set")), offset=body.get("offset", 0),
                             cursor=body.get("cursor"), snippet=bool(body.get("snippet")),
                             explain=bool(body.get("explain")), include_sets=bool(body.get("include_sets")))
                res2 = dict(res); res2["agent"] = agent
                return self._send(200, res2)
            if path == "/v1/search/batch":
                queries = body.get("queries") or []
                if not isinstance(queries, list):
                    return self._send(400, {"error": "queries must be a list"})
                default_k = body.get("k", 10)
                results = []
                for item in queries[:50]:
                    if isinstance(item, str):
                        qq = {"query": item, "k": default_k}
                    elif isinstance(item, dict):
                        qq = dict(item)
                    else:
                        results.append({"error": "bad query item"})
                        continue
                    def getts2(k):
                        v = qq.get(k)
                        return parse_ts(v) if v not in (None, "") else None
                    try:
                        r = search(c, qq.get("query", ""), qq.get("k", default_k), qq.get("level"), qq.get("project"),
                                   qq.get("status", "active"), bool(qq.get("include_all")),
                                   agent=qq.get("agent", body.get("agent")), mode=qq.get("mode", body.get("mode", "hybrid")),
                                   subject=qq.get("subject"), subcategory=qq.get("subcategory"), kind=qq.get("kind"),
                                   tag=qq.get("tag"), event_id=qq.get("event_id"), as_of=getts2("as_of"),
                                   include_historical=bool(qq.get("include_historical")), known_at=getts2("known_at"),
                                   category=resolve_category_filter(c, qq.get("category")),
                                   memory_set=resolve_set_filter(c, qq.get("memory_set")),
                                   offset=qq.get("offset", 0), cursor=qq.get("cursor"), snippet=bool(qq.get("snippet")),
                                   explain=bool(qq.get("explain")), include_sets=bool(qq.get("include_sets")))
                        r["agent"] = agent
                        results.append(r)
                    except Exception as e:
                        results.append({"error": str(e)})
                return self._send(200, {"results": results})
            if path == "/v1/search/sets":
                q = body.get("query", "")
                return self._send(200, {"rows": search_sets(c, q, body.get("k", 10))})
            if path == "/v1/categories/merge":
                if agent != SUPERVISOR:
                    return self._send(403, {"error": "only the supervisor seat can merge categories (create/alias via /v1/remember)"})
                res = merge_categories(c, body.get("source", ""), body.get("target", ""), agent)
                c.commit()
                bump_version()
                return self._send(200, {"ok": True, **res})
            if path == "/v1/memory_set":
                ms = create_memory_set(c, agent, body)
                bump_version()
                return self._send(200, {"ok": True, "memory_set": ms})
            if path == "/v1/memory_set/update":
                ms = update_memory_set(c, agent, body)
                bump_version()
                return self._send(200, {"ok": True, "memory_set": ms})
            if path == "/v1/memory_set/assign":
                mid = body.get("memory_id") or body.get("id")
                lv, row = find_memory(c, mid) if mid else (None, None)
                if not row:
                    return self._send(404, {"error": "memory not found"})
                primary = body.get("memory_set") or body.get("set_id") or body.get("set")
                if primary is not None:
                    primary = resolve_set_ref(c, primary, agent)
                related = body.get("memory_sets")
                if related is not None:
                    if not isinstance(related, list):
                        return self._send(400, {"error": "memory_sets must be a list"})
                    related = [resolve_set_ref(c, x, agent) for x in related]
                set_membership(c, lv, row["id"], primary, related, agent)
                c.commit()
                bump_version()
                return self._send(200, {"ok": True, "id": row["id"], "level": lv, "memory_set": primary})
            if path == "/v1/remember":
                lv = body.get("level")
                errs = {}
                if lv not in LEVELS:
                    errs["level"] = "required; one of " + "/".join(LEVELS)
                content = body.get("content")
                if not isinstance(content, str) or not content.strip():
                    errs["content"] = "required; non-empty string"
                if lv in ("project", "fact", "lesson", "topic", "rules", "agent") and not (isinstance(body.get("project"), str) and body.get("project").strip()):
                    errs["project"] = "required; project name or '全局'"
                kw = body.get("keywords")
                if not isinstance(kw, list) or any(not isinstance(x, str) for x in kw):
                    errs["keywords"] = "required; array of strings (8-13 recommended)"
                imp = body.get("importance", 1)
                if not isinstance(imp, int) or isinstance(imp, bool) or not (0 <= imp <= 4):
                    errs["importance"] = "required; integer 0-4 (default 1)"
                kind = body.get("kind") or DEFAULT_KIND.get(lv, "note")
                if kind not in KINDS:
                    errs["kind"] = "one of " + "/".join(KINDS)
                try:
                    tags_json = norm_tags(body.get("tags"))
                except ValueError as e:
                    errs["tags"] = str(e)
                    tags_json = "[]"
                valid_at = invalid_at = known_at = None
                try:
                    valid_at = parse_ts(body.get("valid_at"))
                except ValueError as e:
                    errs["valid_at"] = str(e)
                try:
                    invalid_at = parse_ts(body.get("invalid_at"))
                except ValueError as e:
                    errs["invalid_at"] = str(e)
                try:
                    known_at = parse_ts(body.get("known_at"))
                except ValueError as e:
                    errs["known_at"] = str(e)
                if valid_at is not None and invalid_at is not None and invalid_at <= valid_at:
                    errs["invalid_at"] = "must be later than valid_at"
                event_id = body.get("event_id")
                if event_id is not None:
                    event_id = event_id.strip() if isinstance(event_id, str) else ""
                ev = get_event(c, event_id) if event_id else None
                if kind == "status" and not event_id:
                    errs["event_id"] = "required when kind=status"
                elif event_id and not ev:
                    errs["event_id"] = "event not found"
                old_refs = []
                try:
                    requested_supersedes = norm_id_list(body.get("supersedes"))
                except ValueError as e:
                    errs["supersedes"] = str(e)
                    requested_supersedes = []
                for old_id in requested_supersedes:
                    olv, orow = find_memory(c, old_id)
                    if not orow:
                        errs["supersedes"] = "memory not found: " + old_id
                    else:
                        old_refs.append((olv, orow))
                # categories
                raw_cats = []
                if body.get("categories") is not None:
                    if isinstance(body.get("categories"), list):
                        raw_cats = body.get("categories")
                    else:
                        raw_cats = [body.get("categories")]
                elif body.get("category") is not None:
                    cc = body.get("category")
                    raw_cats = cc if isinstance(cc, list) else [cc]
                force_new = bool(body.get("force_new_categories"))
                cat_receipt = []
                cat_names = []
                # memory sets resolution (may create)
                primary_set = None
                related_sets = None
                set_receipt = None
                if errs:
                    return self._send(400, {"error": "invalid_fields", "fields": errs,
                        "template": {"level": "/".join(LEVELS), "content": "...", "project": "project name or 全局",
                                     "keywords": ["kw1", "kw2"], "importance": 0,
                                     "title": "...", "subcategory": "...", "goal": "...", "corrected": False,
                                     "kind": "fact/event/decision/preference/lesson/rule/observation/task/status/note/profile",
                                     "tags": ["tag1"], "valid_at": "ISO8601 或毫秒时间戳", "invalid_at": None,
                                     "event_id": "ev...", "supersedes": ["m..."],
                                     "categories": ["学业/期末考试"], "memory_set": "ms... 或 {name, summary}",
                                     "memory_sets": ["ms..."], "known_at": "ISO8601 或毫秒时间戳"}})
                if kind == "status" and agent != ev.get("current_owner") and agent != SUPERVISOR:
                    return self._send(403, {"error": "only current owner or the supervisor seat can write status memory for this event"})
                if kind == "status":
                    for olv in LEVELS:
                        for orow in c.execute(f"SELECT * FROM {olv} WHERE event_id=? AND kind='status' AND status='active'", (event_id,)).fetchall():
                            if all(orow["id"] != x[1]["id"] for x in old_refs):
                                old_refs.append((olv, orow))
                now = now_ms()
                if kind == "status" and valid_at is None:
                    valid_at = now
                expired_at = now if (invalid_at is not None and invalid_at <= now) else None
                new_id = next_id()
                auto_set = False
                try:
                    if body.get("memory_set") is not None:
                        primary_set = resolve_set_ref(c, body.get("memory_set"), agent)
                    if body.get("memory_sets") is not None:
                        rel = body.get("memory_sets")
                        if not isinstance(rel, list):
                            raise ApiError(400, "memory_sets must be a list")
                        related_sets = [resolve_set_ref(c, x, agent) for x in rel]
                    if primary_set is None and body.get("memory_set") is None:
                        primary_set = default_set_for_project(c, body.get("project"))
                        auto_set = bool(primary_set)
                except ApiError as e:
                    return self._send(e.code, {"error": e.message, "fields": {"memory_set": e.message}})
                vals = {"id": new_id, "title": body.get("title"), "content": content,
                        "importance": int(imp), "keywords": json.dumps(kw, ensure_ascii=False),
                        "status": "active", "source_session": body.get("source_session") or ("memhub:" + agent),
                        "agent_id": agent,
                        "hit_count": 0, "created_at": now, "updated_at": now, "last_accessed_at": None,
                        "kind": kind, "tags": tags_json, "valid_at": valid_at, "invalid_at": invalid_at,
                        "expired_at": expired_at, "event_id": event_id or None,
                        "event_revision": ev.get("revision") if ev else None,
                        "supersedes": json.dumps([x[1]["id"] for x in old_refs], ensure_ascii=False) if old_refs else None,
                        "superseded_by": None,
                        "categories": "[]", "memory_set": primary_set,
                        "memory_sets": json.dumps(related_sets or [], ensure_ascii=False),
                        "known_at": known_at if known_at is not None else now}
                if lv == "project":
                    vals.update({"project": body.get("project"), "subcategory": body.get("subcategory")})
                elif lv == "lesson":
                    vals.update({"project": body.get("project"), "corrected": 1 if body.get("corrected") else 0})
                elif lv == "topic":
                    vals.update({"project": body.get("project"), "goal": body.get("goal")})
                elif lv == "agent":
                    sw = body.get("shared_with")
                    if isinstance(sw, list):
                        sw = json.dumps(sw, ensure_ascii=False)
                    vals.update({"project": body.get("project"), "subcategory": body.get("subcategory"),
                                 "subject": body.get("subject"), "shared_with": sw if isinstance(sw, str) else None})
                elif lv in ("fact", "rules"):
                    vals.update({"project": body.get("project")})
                cols = list(vals.keys())
                c.execute(f"INSERT INTO {lv} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", [vals[x] for x in cols])
                if raw_cats:
                    try:
                        cat_names, cat_receipt = attach_categories(c, lv, new_id, raw_cats, agent, force_new)
                    except ValueError as e:
                        c.rollback()
                        return self._send(400, {"error": "invalid_fields", "fields": {"categories": str(e)}})
                classification_pending = not bool(cat_names)
                cat_suggestions = []
                if classification_pending:
                    cat_suggestions = category_suggestions(c, " ".join([str(body.get("project") or ""), str(body.get("title") or ""),
                                                                          " ".join(x for x in kw if isinstance(x, str))])[:2000])
                if primary_set is not None or related_sets is not None:
                    set_membership(c, lv, new_id, primary_set, related_sets, agent)
                for olv, orow in old_refs:
                    oid = orow["id"]
                    if orow["kind"] == "status" or kind == "status":
                        c.execute(f"UPDATE {olv} SET status='superseded', superseded_by=?, invalid_at=COALESCE(invalid_at, ?), expired_at=COALESCE(expired_at, ?) WHERE id=?",
                                  (new_id, valid_at or now, now, oid))
                    else:
                        c.execute(f"UPDATE {olv} SET invalid_at=COALESCE(invalid_at, ?), expired_at=COALESCE(expired_at, ?), superseded_by=? WHERE id=?",
                                  (valid_at or now, now, new_id, oid))
                c.commit()
                nr = c.execute(f"SELECT * FROM {lv} WHERE id=?", (new_id,)).fetchone()
                fts_upsert(c, lv, new_id, nr["title"], nr["content"], nr["keywords"])
                c.commit()
                embedded = ensure_embedding(c, lv, nr)
                for olv, orow in old_refs:
                    vec_index_refresh(c, olv, orow["id"])
                    try:
                        orow2 = c.execute(f"SELECT * FROM {olv} WHERE id=?", (orow["id"],)).fetchone()
                        fts_upsert(c, olv, orow["id"], orow2["title"], orow2["content"], orow2["keywords"])
                    except Exception:
                        pass
                c.commit()
                bump_version()
                receipt = {}
                if cat_receipt:
                    receipt["categories"] = cat_receipt
                receipt["classification_pending"] = classification_pending
                if classification_pending:
                    receipt["category_suggestions"] = cat_suggestions
                ms_info = None
                if primary_set:
                    ps = get_memory_set(c, primary_set)
                    if ps:
                        ms_info = {"id": ps["id"], "name": ps["name"], "summary_version": ps["summary_version"]}
                return self._send(200, {"ok": True, "id": new_id, "level": lv, "embedded": bool(embedded),
                                        "kind": kind, "event_id": event_id or None,
                                        "event_revision": ev.get("revision") if ev else None,
                                        "superseded": [x[1]["id"] for x in old_refs],
                                        "categories": cat_names, "category_receipt": cat_receipt,
                                        "classification_pending": classification_pending,
                                        "memory_set": ms_info, "memory_sets": related_sets or [],
                                        "memory_set_auto": auto_set})
            if path == "/v1/update":
                lv = body.get("level")
                if lv not in LEVELS:
                    return self._send(400, {"error": "bad level"})
                lid = body.get("id")
                row = c.execute(f"SELECT * FROM {lv} WHERE id=?", (lid,)).fetchone()
                if not row:
                    return self._send(404, {"error": "not found"})
                sets, args = [], []
                cat_raw = None
                cat_changed = False
                set_primary_given = False
                set_related_given = False
                try:
                    for k in FIELDS[lv]:
                        if k not in body:
                            continue
                        v = body[k]
                        if k == "keywords":
                            v = json.dumps(v, ensure_ascii=False) if not isinstance(v, str) else v
                        elif k == "shared_with":
                            v = json.dumps(v, ensure_ascii=False) if isinstance(v, list) else v
                        elif k == "tags":
                            v = norm_tags(v)
                        elif k == "categories":
                            cat_raw = v if isinstance(v, list) else ([v] if v is not None else [])
                            cat_changed = True
                            continue
                        elif k == "memory_set":
                            set_primary_given = True
                            continue
                        elif k == "memory_sets":
                            set_related_given = True
                            continue
                        elif k == "kind":
                            if v not in KINDS:
                                return self._send(400, {"error": "invalid_fields", "fields": {"kind": "one of " + "/".join(KINDS)}})
                        elif k in ("valid_at", "invalid_at", "known_at"):
                            v = parse_ts(v)
                        elif k == "event_id":
                            if v not in (None, "") and not get_event(c, v):
                                return self._send(400, {"error": "invalid_fields", "fields": {"event_id": "event not found"}})
                        sets.append(k + "=?")
                        args.append(v)
                except ValueError as e:
                    return self._send(400, {"error": "invalid_fields", "fields": {"value": str(e)}})
                # resolve sets
                new_primary = row["memory_set"]
                new_related = None
                try:
                    if set_primary_given:
                        v = body.get("memory_set")
                        new_primary = resolve_set_ref(c, v, agent) if v is not None else None
                    if set_related_given:
                        v = body.get("memory_sets")
                        if v is None:
                            new_related = []
                        elif isinstance(v, list):
                            new_related = [resolve_set_ref(c, x, agent) for x in v]
                        else:
                            raise ApiError(400, "memory_sets must be a list")
                except ApiError as e:
                    return self._send(e.code, {"error": e.message})
                if not sets and cat_raw is None and not set_primary_given and not set_related_given:
                    return self._send(400, {"error": "nothing to update"})
                new_kind = body.get("kind", row["kind"])
                new_event_id = body.get("event_id", row["event_id"])
                if new_kind == "status" and not new_event_id:
                    return self._send(400, {"error": "invalid_fields", "fields": {"event_id": "required when kind=status"}})
                if new_kind == "status" and new_event_id:
                    ev0 = get_event(c, new_event_id)
                    if ev0 and agent != ev0.get("current_owner") and agent != SUPERVISOR:
                        return self._send(403, {"error": "only current owner or the supervisor seat can update status memory for this event"})
                if "invalid_at" in body:
                    sets.append("expired_at=?")
                    args.append(now_ms() if parse_ts(body.get("invalid_at")) is not None else None)
                if sets:
                    sets.append("updated_at=?")
                    args.append(now_ms())
                    args.append(lid)
                    c.execute(f"UPDATE {lv} SET {','.join(sets)} WHERE id=?", args)
                if cat_raw is not None:
                    try:
                        attach_categories(c, lv, lid, cat_raw, agent, bool(body.get("force_new_categories")))
                    except ValueError as e:
                        c.rollback()
                        return self._send(400, {"error": "invalid_fields", "fields": {"categories": str(e)}})
                if set_primary_given or set_related_given:
                    set_membership(c, lv, lid, new_primary, new_related, agent)
                c.commit()
                nr = c.execute(f"SELECT * FROM {lv} WHERE id=?", (lid,)).fetchone()
                if any(x in body for x in ("title", "content", "keywords")):
                    fts_upsert(c, lv, lid, nr["title"], nr["content"], nr["keywords"])
                    c.commit()
                    ensure_embedding(c, lv, nr)
                vec_index_refresh(c, lv, lid)
                c.commit()
                bump_version()
                return self._send(200, {"ok": True, "id": lid, "level": lv})
            if path == "/v1/event":
                ev = create_event(c, agent, body)
                return self._send(200, {"ok": True, "event": ev})
            if path == "/v1/event/update":
                ev, superseded = update_event(c, agent, body)
                return self._send(200, {"ok": True, "event": ev, "superseded": superseded, "superseded_count": len(superseded)})
            if path == "/v1/admin/token":
                if not check_admin(cfg, body.get("password", "")):
                    return self._send(403, {"error": "bad admin password"})
                target = body.get("agent") or ""
                if not re.match(r"^[\w.\-]{1,40}$", target):
                    return self._send(400, {"error": "bad agent"})
                tok = "mh_" + secrets.token_urlsafe(32)
                cfg.setdefault("tokens", {})[target] = tok
                with open(TOKENS, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, ensure_ascii=False, indent=2)
                os.chmod(TOKENS, 0o600)
                return self._send(200, {"ok": True, "agent": target, "token": tok})
            if path == "/v1/vault/put":
                name = body.get("name") or ""
                pw = body.get("pass") or ""
                if not re.match(r"^[\w.\-]{1,64}$", name) or len(pw) < 6:
                    return self._send(400, {"error": "name or pass too short"})
                vault_put(c, name, body.get("value", ""), pw)
                return self._send(200, {"ok": True, "name": name})
            return self._send(404, {"error": "no such endpoint"})
        except ApiError as e:
            return self._send(e.code, {"error": e.message})
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:
            return self._send(500, {"error": str(e)})
        finally:
            c.close()


def ensure_schema():
    global _FTS_OK
    c = db()
    try:
        c.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
        c.execute("""CREATE TABLE IF NOT EXISTS categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, parent TEXT, description TEXT,
            status TEXT NOT NULL DEFAULT 'provisional', usage_count INTEGER NOT NULL DEFAULT 0,
            created_by TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS category_aliases (
            alias TEXT PRIMARY KEY, canonical TEXT NOT NULL, created_by TEXT, created_at INTEGER NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS memory_categories (
            memory_id TEXT NOT NULL, level TEXT NOT NULL, category TEXT NOT NULL,
            assigned_by TEXT, assigned_at INTEGER, PRIMARY KEY(memory_id, level, category))""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_memory_categories_cat ON memory_categories(category)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_memory_categories_mid ON memory_categories(memory_id)")
        c.execute("""CREATE TABLE IF NOT EXISTS memory_sets (
            id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, summary TEXT NOT NULL,
            summary_version INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'active',
            created_by TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
            summary_updated_at INTEGER NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS memory_set_members (
            memory_id TEXT NOT NULL, level TEXT NOT NULL, set_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'primary',
            assigned_by TEXT, assigned_at INTEGER, PRIMARY KEY(memory_id, level, set_id, role))""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_memory_set_members_set ON memory_set_members(set_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_memory_set_members_mid ON memory_set_members(memory_id)")
        c.execute("""CREATE TABLE IF NOT EXISTS agent (
            id TEXT PRIMARY KEY, title TEXT, content TEXT NOT NULL, importance INTEGER NOT NULL DEFAULT 1,
            keywords TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT 'active', source_session TEXT,
            hit_count INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
            last_accessed_at INTEGER, project TEXT, subcategory TEXT, subject TEXT, shared_with TEXT,
            agent_id TEXT, editHistory_infoFrom TEXT)""")
        extra_cols = [("kind", "TEXT"), ("tags", "TEXT"), ("valid_at", "INTEGER"), ("invalid_at", "INTEGER"),
                      ("expired_at", "INTEGER"), ("supersedes", "TEXT"), ("superseded_by", "TEXT"),
                      ("event_id", "TEXT"), ("event_revision", "INTEGER"),
                      ("categories", "TEXT DEFAULT '[]'"), ("memory_set", "TEXT"), ("memory_sets", "TEXT DEFAULT '[]'"),
                      ("known_at", "INTEGER")]
        for lv in LEVELS:
            c.execute(f"""CREATE TABLE IF NOT EXISTS {lv} (
                id TEXT PRIMARY KEY, title TEXT, content TEXT NOT NULL, importance INTEGER NOT NULL DEFAULT 1,
                keywords TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT 'active', source_session TEXT,
                hit_count INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                last_accessed_at INTEGER, project TEXT, subcategory TEXT, corrected INTEGER, goal TEXT,
                subject TEXT, shared_with TEXT, agent_id TEXT, editHistory_infoFrom TEXT)""")
            cols = [r[1] for r in c.execute(f"PRAGMA table_info({lv})").fetchall()]
            if "agent_id" not in cols:
                c.execute(f"ALTER TABLE {lv} ADD COLUMN agent_id TEXT")
            for name, typ in extra_cols:
                if name not in cols:
                    c.execute(f"ALTER TABLE {lv} ADD COLUMN {name} {typ}")
            c.execute(f"UPDATE {lv} SET agent_id = CASE WHEN source_session LIKE 'memhub:%' THEN substr(source_session, 8) ELSE ? END WHERE agent_id IS NULL OR agent_id = ''", (DEFAULT_AGENT,))
            c.execute(f"UPDATE {lv} SET kind=? WHERE kind IS NULL OR kind=''", (DEFAULT_KIND.get(lv, "note"),))
            c.execute(f"UPDATE {lv} SET tags='[]' WHERE tags IS NULL OR tags=''")
            c.execute(f"UPDATE {lv} SET categories='[]' WHERE categories IS NULL OR categories=''")
            c.execute(f"UPDATE {lv} SET memory_sets='[]' WHERE memory_sets IS NULL OR memory_sets=''")
            c.execute(f"UPDATE {lv} SET known_at=created_at WHERE known_at IS NULL")
            for suffix, col in (("event", "event_id"), ("kind", "kind"), ("status", "status"), ("project", "project")):
                if col == "project" and lv in ("soul", "user"):
                    continue
                if col not in [r[1] for r in c.execute(f"PRAGMA table_info({lv})").fetchall()]:
                    continue
                c.execute(f"CREATE INDEX IF NOT EXISTS idx_{lv}_{suffix} ON {lv}({col})")
            idx_list = [("kind_status", "(kind, status)"),
                        ("agent_status", "(agent_id, status)"),
                        ("status_valid", "(status, valid_at, invalid_at, expired_at)"),
                        ("memory_set", "(memory_set)")]
            if lv not in ("soul", "user"):
                idx_list.insert(0, ("project_status", "(project, status)"))
            for iname, icols in idx_list:
                try:
                    c.execute(f"CREATE INDEX IF NOT EXISTS idx_{lv}_{iname} ON {lv}{icols}")
                except Exception as e:
                    sys.stderr.write("index create failed %s.%s: %s\n" % (lv, iname, e))
        c.execute("""CREATE TABLE IF NOT EXISTS events (
            event_id TEXT PRIMARY KEY, project TEXT NOT NULL, title TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open',
            current_owner TEXT, revision INTEGER NOT NULL DEFAULT 1, handoff_chain TEXT NOT NULL DEFAULT '[]',
            evidence TEXT, kind TEXT NOT NULL DEFAULT 'event', tags TEXT NOT NULL DEFAULT '[]',
            created_by TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, closed_at INTEGER)""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_events_project ON events(project)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_events_status ON events(status)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_events_owner ON events(current_owner)")
        c.execute("CREATE TABLE IF NOT EXISTS embeddings(id TEXT PRIMARY KEY, level TEXT, model TEXT, dim INTEGER, hash TEXT, vector BLOB, updated_at INTEGER)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_embeddings_level ON embeddings(level)")
        try:
            c.execute("CREATE VIRTUAL TABLE IF NOT EXISTS mem_fts USING fts5(memory_id UNINDEXED, level UNINDEXED, grams, tokenize='unicode61')")
            c.execute("CREATE VIRTUAL TABLE IF NOT EXISTS memory_set_fts USING fts5(set_id UNINDEXED, name, summary, tokenize='unicode61')")
            _FTS_OK = True
        except Exception as e:
            sys.stderr.write("FTS5 unavailable: %s\n" % e)
            _FTS_OK = False
        c.commit()
        fts_ver = c.execute("SELECT value FROM meta WHERE key='fts_version'").fetchone()
        if _FTS_OK and (not fts_ver or fts_ver[0] != FTS_VERSION):
            t0 = time.time()
            rebuild_fts(c)
            c.execute("INSERT INTO meta(key,value) VALUES('fts_version',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (FTS_VERSION,))
            c.commit()
            sys.stderr.write("fts rebuilt in %.2fs\n" % (time.time() - t0))
    finally:
        c.close()


def main():
    ensure_schema()
    try:
        c = db()
        vec_index_build(c)
        c.close()
    except Exception as e:
        sys.stderr.write("vec index build failed: %s\n" % e)
    servers = []
    for host, port in BIND:
        try:
            s = ThreadingHTTPServer((host, port), H)
            threading.Thread(target=s.serve_forever, name=f"{host}:{port}", daemon=True).start()
            servers.append(s)
            sys.stderr.write("memhub listening %s:%s\n" % (host, port))
        except Exception as e:
            sys.stderr.write("bind %s:%s failed: %s\n" % (host, port, e))
    if not servers:
        raise SystemExit(1)
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
