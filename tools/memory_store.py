#!/usr/bin/env python3
"""memory_store.py — durable user-preference memory on the ai-platform mesh.

Storage:  Qdrant `user_preferences` (bge-m3, 1024d, cosine) + Postgres `user_preferences` (source of truth)
Retrieval: vector recall -> bge-reranker-large rerank -> top-k
Digest:    ARIA-27B-Multimodal summarizes observations; auto-refresh at N new observations

Subcommands:
  init                       create Qdrant collection + PG tables (idempotent)
  add TEXT [--user U]        store an observation (auto-digest when trigger hit)
  recall QUERY [--top-k N]  two-stage retrieval (results carry stability/confidence/conversation_id)
  promote --pg-id N         promote a confirmed transient observation to stable
  digest [--force]          (re)generate LLM digest of stored preferences
  list [--kind K]           list stored items
  stats                     counts + digest age
"""
import argparse
import json
import os
import sys
import time
import uuid
import urllib.error
import urllib.request
from datetime import datetime, timezone
from dotenv import load_dotenv

import psycopg2

# Anchor to the canonical .env regardless of CWD (tools/ -> /ai-platform/).
_ENV_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
load_dotenv(_ENV_PATH)

CFG = {
    "embed_url": os.environ.get("EMB_URL", "http://llama-cpp-embedding:8082/v1/embeddings"),
    "rerank_url": os.environ.get("RR_URL", "http://llama-cpp-reranker:8083/v1/rerank"),
    "llm_url": os.environ.get("LLM_URL", "http://llama-cpp-server:8080/v1/chat/completions"),
    "qdrant": os.environ.get("QDRANT_URL", "http://qdrant:6333"),
    "pg": dict(
        host=os.getenv("PG_HOST"),
        port=int(os.environ.get("PG_PORT", "5432")),
        dbname=os.getenv("PG_DB"),
        user=os.getenv("PG_USER"),
        password=os.getenv("PG_PASS"),
    ),
    "collection": os.environ.get("MS_COLLECTION", "user_preferences"),
    "embed_model": "bge-m3",
    "rerank_model": "bge-reranker-large",
    "llm_model": "ARIA-27B-Multimodal",
    "dims": 1024,
    "auto_refresh_trigger": 5,
    "digest_stale_days": 7,
}


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def http_json(url, payload=None, method=None):
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"},
        method=method or ("POST" if data is not None else "GET"),
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} from {url}: {e.read().decode()[:500]}") from None


# ---------- embedding / rerank / llm ----------

def embed(texts):
    if isinstance(texts, str):
        texts = [texts]
    d = http_json(CFG["embed_url"], {"model": CFG["embed_model"], "input": texts, "dimensions": CFG["dims"]})
    return [p["embedding"] for p in d["data"]]


def rerank(query, docs):
    if not docs:
        return []
    d = http_json(CFG["rerank_url"], {
        "model": CFG["rerank_model"], "query": query,
        "texts": [x["text"] for x in docs],
    })
    for item in d:
        docs[item["index"]]["rerank_score"] = item["score"]
    docs.sort(key=lambda x: x.get("rerank_score", -1e9), reverse=True)
    return docs


DIGEST_SYS = (
    "You are ARIA, a precise assistant maintaining a persistent user-profile memory. "
    "Merge the raw observations into the previous digest. Output a compact digest (max 120 words) "
    "in plain text with exactly two sections: 'PREFERENCES:' (bullet list of stable user preferences) "
    "and 'ENVIRONMENT:' (key facts about their stack, tools, conventions). "
    "Keep only durable facts; discard one-off chatter. No markdown headers, no preamble."
)


def llm_digest(user_id):
    obs = observations_since(user_id)
    if not obs and not latest_digest(user_id):
        raise RuntimeError("nothing to digest")
    prev = latest_digest(user_id)
    prev_txt = prev["content"] if prev else "(none)"
    obs_txt = "\n".join(f"- {o['content']}" for o in obs[:100])
    for attempt in range(2):
        resp = http_json(CFG["llm_url"], {
            "model": CFG["llm_model"],
            "messages": [
                {"role": "system", "content": DIGEST_SYS},
                {"role": "user", "content": (
                    f"PREVIOUS DIGEST:\n{prev_txt}\n\n"
                    f"RAW OBSERVATIONS ({len(obs)}):\n{obs_txt}\n\n"
                    "Write the updated digest now."
                    + ("\nNOTE: keep internal reasoning under 80 tokens." if attempt else "")
                )},
            ],
            "temperature": 0.2,
            "max_tokens": 1500,
        })
        msg = resp["choices"][0]["message"]
        text = (msg.get("content") or "").strip()
        if len(text) >= 20:
            return text
        # Reasoning-model fallback: if content is empty, the final answer may
        # have landed in reasoning_content; retry with a tighter reasoning budget.
        if len((msg.get("reasoning_content") or "").strip()) < 20:
            raise RuntimeError("digest generation produced no usable output")
    raise RuntimeError("digest generation produced no usable output after retry")


# ---------- qdrant ----------

def _q_status():
    try:
        r = http_json(f"{CFG['qdrant']}/collections/{CFG['collection']}")
        return r.get("result", {}).get("status")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        return "missing"


def q_init():
    st = _q_status()
    if st == "missing":
        http_json(f"{CFG['qdrant']}/collections/{CFG['collection']}",
                  {"vectors": {"size": CFG["dims"], "distance": "Cosine"}}, method="PUT")
    deadline = time.time() + 30
    while time.time() < deadline:
        st = _q_status()
        if st == "green":
            return "ready"
        if st == "red":
            raise RuntimeError(f"collection init failed (red)")
        time.sleep(1)
    return f"not_ready:{st}"


def q_add(text, vector, user_id, kind, source, extra=None):
    pid = str(uuid.uuid4())
    payload = {"user_id": user_id, "text": text, "kind": kind,
               "source": source, "created_at": now_iso()}
    if extra:
        payload.update(extra)
    http_json(f"{CFG['qdrant']}/collections/{CFG['collection']}/points", {
        "wait": True,
        "points": [{"id": pid, "vector": vector, "payload": payload}],
    }, method="PUT")
    return pid


def q_search(vector, limit=20, user_id=None, kind=None):
    body = {"vector": vector, "limit": limit, "with_payload": True}
    must = []
    if user_id:
        must.append({"key": "user_id", "match": {"value": user_id}})
    if kind:
        must.append({"key": "kind", "match": {"value": kind}})
    if must:
        body["filter"] = {"must": must}
    r = http_json(f"{CFG['qdrant']}/collections/{CFG['collection']}/points/search", body)
    return r.get("result", [])


def q_delete(user_id, kind):
    http_json(f"{CFG['qdrant']}/collections/{CFG['collection']}/points/delete", {
        "filter": {"must": [
            {"key": "user_id", "match": {"value": user_id}},
            {"key": "kind", "match": {"value": kind}},
        ]},
    })


# ---------- postgres ----------

def pg_connect():
    con = psycopg2.connect(**CFG["pg"])
    con.autocommit = True
    return con


def pg_init():
    con = pg_connect()
    cur = con.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_preferences (
            id SERIAL PRIMARY KEY,
            user_id TEXT NOT NULL DEFAULT 'zakk',
            kind TEXT NOT NULL CHECK (kind IN ('observation', 'digest')),
            content TEXT NOT NULL,
            source TEXT DEFAULT 'memory_store',
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )""")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_up_user_kind ON user_preferences(user_id, kind)")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS conversations (
            id BIGSERIAL PRIMARY KEY,
            session_id TEXT UNIQUE NOT NULL,
            user_id TEXT NOT NULL DEFAULT 'zakk',
            source TEXT DEFAULT 'llama.app',
            name TEXT,
            started_at TIMESTAMPTZ,
            last_turn_at TIMESTAMPTZ,
            metadata JSONB DEFAULT '{}'
        )""")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS conversation_turns (
            id BIGSERIAL PRIMARY KEY,
            session_id TEXT NOT NULL REFERENCES conversations(session_id),
            seq INT NOT NULL,
            msg_id TEXT,
            parent_id TEXT,
            role TEXT NOT NULL CHECK (role IN ('user','assistant','tool','system')),
            content TEXT,
            reasoning TEXT,
            tool_calls JSONB,
            tool_call_id TEXT,
            attachments JSONB DEFAULT '[]',
            model TEXT,
            created_at TIMESTAMPTZ,
            UNIQUE (session_id, seq)
        )""")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_ct_session ON conversation_turns(session_id, seq)")
    cur.execute("""
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'user_preferences' AND column_name = 'conversation_id') THEN
                ALTER TABLE user_preferences ADD COLUMN conversation_id TEXT REFERENCES conversations(session_id);
            END IF;
            IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'user_preferences' AND column_name = 'turn_seq_start') THEN
                ALTER TABLE user_preferences ADD COLUMN turn_seq_start INT;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'user_preferences' AND column_name = 'turn_seq_end') THEN
                ALTER TABLE user_preferences ADD COLUMN turn_seq_end INT;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'user_preferences' AND column_name = 'evidence') THEN
                ALTER TABLE user_preferences ADD COLUMN evidence TEXT;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'user_preferences' AND column_name = 'stability') THEN
                ALTER TABLE user_preferences ADD COLUMN stability TEXT NOT NULL DEFAULT 'stable' CHECK (stability IN ('stable','transient'));
            END IF;
            IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'user_preferences' AND column_name = 'confidence') THEN
                ALTER TABLE user_preferences ADD COLUMN confidence NUMERIC(3,2);
            END IF;
        END $$""")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS agent_task_ledger (
            id SERIAL PRIMARY KEY,
            task TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            notes TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )""")
    con.close()


def pg_insert(user_id, kind, content, source, conv_id=None, seq_start=None,
              seq_end=None, evidence=None, stability="stable", confidence=None):
    con = pg_connect()
    cur = con.cursor()
    cur.execute(
        "INSERT INTO user_preferences (user_id, kind, content, source, conversation_id, "
        "turn_seq_start, turn_seq_end, evidence, stability, confidence) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (user_id, kind, content, source, conv_id, seq_start, seq_end, evidence,
         stability, confidence))
    con.close()


def latest_digest(user_id):
    con = pg_connect()
    cur = con.cursor()
    cur.execute(
        "SELECT content, created_at FROM user_preferences "
        "WHERE user_id=%s AND kind='digest' ORDER BY created_at DESC LIMIT 1", (user_id,))
    row = cur.fetchone()
    con.close()
    return {"content": row[0], "created_at": row[1]} if row else None


def observations_since(user_id, limit=100):
    con = pg_connect()
    cur = con.cursor()
    cur.execute(
        "SELECT content, created_at FROM user_preferences "
        "WHERE user_id=%s AND kind='observation' AND ("
        "  (SELECT max(created_at) FROM user_preferences WHERE user_id=%s AND kind='digest') IS NULL"
        "  OR created_at > (SELECT max(created_at) FROM user_preferences WHERE user_id=%s AND kind='digest')"
        ") ORDER BY created_at DESC LIMIT %s",
        (user_id, user_id, user_id, limit))
    rows = cur.fetchall()
    con.close()
    return [{"content": r[0], "created_at": r[1]} for r in rows]


def pending_count(user_id):
    con = pg_connect()
    cur = con.cursor()
    cur.execute(
        "SELECT COUNT(*) FROM user_preferences "
        "WHERE user_id=%s AND kind='observation' AND ("
        "  (SELECT max(created_at) FROM user_preferences WHERE user_id=%s AND kind='digest') IS NULL"
        "  OR created_at > (SELECT max(created_at) FROM user_preferences WHERE user_id=%s AND kind='digest')"
        ")",
        (user_id, user_id, user_id))
    n = cur.fetchone()[0]
    con.close()
    return n


def store_observation(text, user_id, source="conversation_insights",
                      stability="stable", confidence=None, evidence=None,
                      conv_id=None, seq_start=None, seq_end=None,
                      no_refresh=False, dedup=True, dedup_threshold=0.92):
    """Store one fact via add semantics: embed -> dedup check -> Qdrant + PG,
    auto-digest at trigger. Returns {status: stored|dedup_skip, ...}."""
    vec = embed(text)[0]
    if dedup:
        hits = q_search(vec, limit=1, user_id=user_id, kind="observation")
        if hits:
            top = hits[0]
            if top.get("score", 0) > dedup_threshold:
                return {"status": "dedup_skip", "score": round(top["score"], 4),
                        "matched": (top.get("payload") or {}).get("text", "")[:120]}
    extra = {"stability": stability, "confidence": confidence,
             "conversation_id": conv_id, "turn_seq_start": seq_start,
             "turn_seq_end": seq_end, "evidence": evidence}
    pid = q_add(text, vec, user_id, "observation", source, extra=extra)
    pg_insert(user_id, "observation", text, source, conv_id=conv_id,
              seq_start=seq_start, seq_end=seq_end, evidence=evidence,
              stability=stability, confidence=confidence)
    out = {"status": "stored", "id": pid, "pending_since_digest": pending_count(user_id)}
    if not no_refresh and out["pending_since_digest"] >= CFG["auto_refresh_trigger"]:
        out["digest"] = cmd_digest_make(user_id)
    return out


# ---------- commands ----------

def cmd_init(_args):
    pg_init()
    out = {"qdrant_collection": q_init(), "pg": "ok"}
    print(json.dumps(out))


def cmd_add(args):
    user = args.user
    vec = embed(args.text)[0]
    pid = q_add(args.text, vec, user, "observation", args.source)
    pg_insert(user, "observation", args.text, args.source)
    pending = pending_count(user)
    out = {"status": "stored", "id": pid, "pending_since_digest": pending}
    if not args.no_refresh and pending >= CFG["auto_refresh_trigger"]:
        out["digest"] = cmd_digest_make(user)
    print(json.dumps(out, default=str))


def cmd_digest(args):
    user = args.user
    if not args.force:
        prev = latest_digest(user)
        pending = pending_count(user)
        if prev and pending < CFG["auto_refresh_trigger"]:
            print(json.dumps({"status": "skipped", "reason": "below trigger",
                              "pending": pending, "trigger": CFG["auto_refresh_trigger"]}))
            return
    print(json.dumps(cmd_digest_make(user), default=str))


def cmd_digest_make(user):
    text = llm_digest(user)
    q_delete(user, "digest")
    q_add(text, embed(text)[0], user, "digest", "llm_digest")
    pg_insert(user, "digest", text, "llm_digest")
    return {"status": "refreshed", "digest": text}


def cmd_recall(args):
    user = args.user
    qv = embed(args.query)[0]
    cands = q_search(qv, limit=args.candidates, user_id=user)
    docs = [{
        "text": p["payload"].get("text", ""),
        "kind": p["payload"].get("kind", ""),
        "created_at": p["payload"].get("created_at"),
        "stability": p["payload"].get("stability"),
        "confidence": p["payload"].get("confidence"),
        "conversation_id": p["payload"].get("conversation_id"),
        "evidence": p["payload"].get("evidence"),
    } for p in cands]
    docs = rerank(args.query, docs)[: args.top_k]
    prev = latest_digest(user)
    stale = True
    if prev:
        dt = prev["created_at"]
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        stale = (datetime.now(timezone.utc) - dt).days >= CFG["digest_stale_days"]
    out = {
        "query": args.query,
        "results": [{"text": d["text"], "kind": d["kind"],
                     "rerank_score": d.get("rerank_score"),
                     "created_at": d.get("created_at"),
                     "stability": d.get("stability"),
                     "confidence": d.get("confidence"),
                     "conversation_id": d.get("conversation_id"),
                     "evidence": d.get("evidence")} for d in docs],
        "digest_stale": stale,
    }
    if prev and not stale:
        out["digest"] = prev["content"]
    print(json.dumps(out, default=str))


def cmd_list(args):
    con = pg_connect()
    cur = con.cursor()
    sel = ("SELECT kind, content, source, created_at, stability, confidence, "
           "conversation_id, evidence FROM user_preferences")
    if args.kind:
        cur.execute(sel + " WHERE user_id=%s AND kind=%s ORDER BY created_at DESC LIMIT %s",
                    (args.user, args.kind, args.limit))
    else:
        cur.execute(sel + " WHERE user_id=%s ORDER BY created_at DESC LIMIT %s",
                    (args.user, args.limit))
    rows = cur.fetchall()
    con.close()
    print(json.dumps([{"kind": r[0], "content": r[1], "source": r[2],
                       "created_at": str(r[3]), "stability": r[4],
                       "confidence": r[5], "conversation_id": r[6],
                       "evidence": (r[7][:120] + "…") if r[7] and len(r[7]) > 120 else r[7]}
                      for r in rows], default=str))


def cmd_stats(args):
    con = pg_connect()
    cur = con.cursor()
    cur.execute(
        "SELECT kind, COUNT(*) FROM user_preferences WHERE user_id=%s GROUP BY kind", (args.user,))
    counts = {r[0]: r[1] for r in cur.fetchall()}
    prev = latest_digest(args.user)
    con.close()
    out = {
        "user": args.user,
        "counts": counts,
        "pending_since_digest": counts.get("observation", 0) if not prev else pending_count(args.user),
        "last_digest": None if not prev else str(prev["created_at"]),
    }
    print(json.dumps(out, default=str))


def cmd_promote(args):
    con = pg_connect()
    cur = con.cursor()
    cur.execute("SELECT content, user_id FROM user_preferences "
                "WHERE id=%s AND kind='observation'", (args.pg_id,))
    row = cur.fetchone()
    if row is None:
        con.close()
        print(json.dumps({"error": f"no observation with pg id {args.pg_id}"}))
        return
    content, user_id = row
    cur.execute("UPDATE user_preferences SET stability='stable', confidence=1.0 "
                "WHERE id=%s", (args.pg_id,))
    con.close()
    pid = None
    scroll = http_json(f"{CFG['qdrant']}/collections/{CFG['collection']}/points?limit=200&with_payload=true")
    for p in scroll.get("result", {}).get("points", []):
        pl = p.get("payload") or {}
        if pl.get("text") == content and pl.get("user_id") == user_id:
            pid = p["id"]
            break
    if pid:
        http_json(f"{CFG['qdrant']}/collections/{CFG['collection']}/points/set-payload",
                  {"points": [{"id": pid, "payload": {"stability": "stable", "confidence": 1.0}}]})
    print(json.dumps({"status": "promoted", "pg_id": args.pg_id, "qdrant_point": pid}))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="create collection + tables")

    p = sub.add_parser("add")
    p.add_argument("text")
    p.add_argument("--user", default="zakk")
    p.add_argument("--source", default="manual")
    p.add_argument("--no-refresh", action="store_true")

    p = sub.add_parser("recall")
    p.add_argument("query")
    p.add_argument("--user", default="zakk")
    p.add_argument("--top-k", type=int, default=5)
    p.add_argument("--candidates", type=int, default=20)

    p = sub.add_parser("digest")
    p.add_argument("--user", default="zakk")
    p.add_argument("--force", action="store_true")

    p = sub.add_parser("list")
    p.add_argument("--user", default="zakk")
    p.add_argument("--kind", choices=["observation", "digest"], default=None)
    p.add_argument("--limit", type=int, default=50)

    p = sub.add_parser("stats")
    p.add_argument("--user", default="zakk")

    p = sub.add_parser("promote")
    p.add_argument("--pg-id", type=int, required=True)

    args = ap.parse_args()
    handlers = {"init": cmd_init, "add": cmd_add, "recall": cmd_recall,
                "digest": cmd_digest, "list": cmd_list, "stats": cmd_stats,
                "promote": cmd_promote}
    try:
        handlers[args.cmd](args)
    except Exception as e:
        print(json.dumps({"error": f"{type(e).__name__}: {e}"}))
        sys.exit(1)


if __name__ == "__main__":
    main()
