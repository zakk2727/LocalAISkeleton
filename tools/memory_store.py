"""memory_store.py — durable user-preference memory on the ai-platform mesh.

Storage:  Qdrant `user_preferences` (named dense bge-m3 1024d + sparse BM25/IDF) + Postgres `user_preferences`
Retrieval: Qdrant hybrid RRF recall -> bge-reranker-large rerank -> top-k
Digest:    ARIA-27B-Multimodal summarizes observations; auto-refresh at N new observations

Subcommands:
  init                       create Qdrant hybrid collection + PG tables (idempotent)
  migrate                    recreate Qdrant collection with named dense+sparse vectors & backfill from PG
  add TEXT [--user U]        store an observation (auto-digest when trigger hit)
  recall QUERY [--top-k N]   hybrid RRF + rerank retrieval
  promote --pg-id N          promote a confirmed transient observation to stable
  digest [--force]           (re)generate LLM digest of stored preferences
  list [--kind K]            list stored items
  stats                      counts + digest age
"""
import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Optional

import httpx
import psycopg2
from dotenv import load_dotenv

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
    "sparse_vocab_mod": 2**20,
    "auto_refresh_trigger": 5,
    "digest_stale_days": 7,
}

_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "for", "if", "in",
    "into", "is", "it", "no", "not", "of", "on", "or", "such", "that", "the",
    "their", "then", "there", "these", "they", "this", "to", "was", "will", "with",
})
_TOKEN_RE = re.compile(r"[a-z0-9_./:-]{2,}")

DIGEST_SYS = (
    "You are ARIA, a precise assistant maintaining a persistent user-profile memory. "
    "Merge the raw observations into the previous digest. Output a compact digest (max 120 words) "
    "in plain text with exactly two sections: 'PREFERENCES:' (bullet list of stable user preferences) "
    "and 'ENVIRONMENT:' (key facts about their stack, tools, conventions). "
    "Keep only durable facts; discard one-off chatter. No markdown headers, no preamble."
)

_HTTP_CLIENT: Optional[httpx.AsyncClient] = None


def get_http_client() -> httpx.AsyncClient:
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
        _HTTP_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0),
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
        )
    return _HTTP_CLIENT


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

async def http_json(url: str, payload: Any = None, method: Optional[str] = None) -> Any:
    client = get_http_client()
    req_method = method or ("POST" if payload is not None else "GET")
    resp = await client.request(req_method, url, json=payload)
    if resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code} from {url}: {resp.text[:500]}")
    return resp.json()

@contextmanager
def pg_session():
    con = psycopg2.connect(**CFG["pg"])
    con.autocommit = True
    try:
        with con.cursor() as cur:
            yield cur
    finally:
        con.close()

# ---------- Dense + Sparse Encoding & Reranking ----------

def encode_sparse(text: str, k1: float = 1.5) -> dict[str, list]:
    """Deterministic sublinear-TF sparse vector matching knowledge_memory.py."""
    tokens = [
        t for t in _TOKEN_RE.findall(text.lower())
        if t not in _STOPWORDS and not t.isdigit()
    ]
    if not tokens:
        return {"indices": [0], "values": [0.0]}

    counts = Counter(tokens)
    bucket_weights: dict[int, float] = {}
    mod = CFG["sparse_vocab_mod"]

    for tok, tf in counts.items():
        weight = (tf * (k1 + 1.0)) / (tf + k1)
        h = int.from_bytes(hashlib.blake2b(tok.encode("utf-8"), digest_size=4).digest(), "little") % mod
        bucket_weights[h] = bucket_weights.get(h, 0.0) + round(weight, 4)

    sorted_items = sorted(bucket_weights.items())
    return {
        "indices": [idx for idx, _ in sorted_items],
        "values": [val for _, val in sorted_items],
    }

async def embed(texts: str | list[str]) -> list[list[float]]:
    if isinstance(texts, str):
        texts = [texts]
    data = await http_json(
        CFG["embed_url"],
        {"model": CFG["embed_model"], "input": texts, "dimensions": CFG["dims"]},
    )
    return [p["embedding"] for p in data["data"]]

async def encode_hybrid(text: str) -> tuple[list[float], dict[str, list]]:
    dense = (await embed(text))[0]
    sparse = encode_sparse(text)
    return dense, sparse

async def rerank(query: str, docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not docs:
        return []
    safe_query = query[:220]
    max_doc_chars = max(300, 950 - len(safe_query))
    data = await http_json(
        CFG["rerank_url"],
        {
            "model": CFG["rerank_model"],
            "query": safe_query,
            "texts": [x["text"][:max_doc_chars] for x in docs],
        },
    )
    for item in data:
        docs[item["index"]]["rerank_score"] = item["score"]
    docs.sort(key=lambda x: x.get("rerank_score", -1e9), reverse=True)
    return docs

# ---------- Qdrant Hybrid Helpers ----------

async def _q_status() -> str:
    client = get_http_client()
    resp = await client.get(f"{CFG['qdrant']}/collections/{CFG['collection']}")
    if resp.status_code == 404:
        return "missing"
    resp.raise_for_status()
    return resp.json().get("result", {}).get("status", "unknown")

async def q_init() -> str:
    st = await _q_status()
    if st == "missing":
        await http_json(
            f"{CFG['qdrant']}/collections/{CFG['collection']}",
            {
                "vectors": {
                    "dense": {"size": CFG["dims"], "distance": "Cosine"},
                },
                "sparse_vectors": {
                    "sparse": {"modifier": "idf"},
                },
            },
            method="PUT",
        )
        for field_name, field_schema in [
            ("user_id", "keyword"),
            ("kind", "keyword"),
            ("stability", "keyword"),
            ("conversation_id", "keyword"),
        ]:
            await http_json(
                f"{CFG['qdrant']}/collections/{CFG['collection']}/index",
                {"field_name": field_name, "field_schema": field_schema},
                method="PUT",
            )
    deadline = time.time() + 30
    while time.time() < deadline:
        st = await _q_status()
        if st == "green":
            return "ready"
        if st == "red":
            raise RuntimeError("Qdrant collection init failed (red)")
        await asyncio.sleep(0.5)
    return f"not_ready:{st}"

async def q_add(
    text: str,
    dense_vec: list[float],
    sparse_vec: dict[str, list],
    user_id: str,
    kind: str,
    source: str,
    extra: Optional[dict[str, Any]] = None,
    point_id: Optional[str] = None,
) -> str:
    pid = point_id or str(uuid.uuid4())
    payload = {
        "user_id": user_id,
        "text": text,
        "kind": kind,
        "source": source,
        "created_at": now_iso(),
    }
    if extra:
        payload.update(extra)
    await http_json(
        f"{CFG['qdrant']}/collections/{CFG['collection']}/points",
        {
            "wait": True,
            "points": [
                {
                    "id": pid,
                    "vector": {
                        "dense": dense_vec,
                        "sparse": sparse_vec,
                    },
                    "payload": payload,
                }
            ],
        },
        method="PUT",
    )
    return pid

async def q_search_dense(
    dense_vec: list[float],
    limit: int = 1,
    user_id: Optional[str] = None,
    kind: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Dense-only query used for exact cosine deduplication checks."""
    body: dict[str, Any] = {
        "query": dense_vec,
        "using": "dense",
        "limit": limit,
        "with_payload": True,
    }
    must = []
    if user_id:
        must.append({"key": "user_id", "match": {"value": user_id}})
    if kind:
        must.append({"key": "kind", "match": {"value": kind}})
    if must:
        body["filter"] = {"must": must}
    res = await http_json(f"{CFG['qdrant']}/collections/{CFG['collection']}/points/query", body)
    return res.get("result", {}).get("points", [])

async def q_search_hybrid(
    dense_vec: list[float],
    sparse_vec: dict[str, list],
    limit: int = 20,
    user_id: Optional[str] = None,
    kind: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Named dense + sparse RRF fusion query."""
    body: dict[str, Any] = {
        "prefetch": [
            {"query": dense_vec, "using": "dense", "limit": limit},
            {"query": sparse_vec, "using": "sparse", "limit": limit},
        ],
        "query": {"fusion": "rrf"},
        "limit": limit,
        "with_payload": True,
    }
    must = []
    if user_id:
        must.append({"key": "user_id", "match": {"value": user_id}})
    if kind:
        must.append({"key": "kind", "match": {"value": kind}})
    if must:
        body["filter"] = {"must": must}
    res = await http_json(f"{CFG['qdrant']}/collections/{CFG['collection']}/points/query", body)
    return res.get("result", {}).get("points", [])

async def q_delete(user_id: str, kind: str) -> None:
    await http_json(
        f"{CFG['qdrant']}/collections/{CFG['collection']}/points/delete",
        {
            "filter": {
                "must": [
                    {"key": "user_id", "match": {"value": user_id}},
                    {"key": "kind", "match": {"value": kind}},
                ]
            }
        },
    )

# ---------- Postgres Helpers (Single-Cursor Reuse) ----------

def _pg_init_cur(cur) -> None:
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

def _pg_insert_cur(
    cur,
    user_id: str,
    kind: str,
    content: str,
    source: str,
    conv_id=None,
    seq_start=None,
    seq_end=None,
    evidence=None,
    stability: str = "stable",
    confidence=None,
) -> int:
    cur.execute(
        "INSERT INTO user_preferences (user_id, kind, content, source, conversation_id, "
        "turn_seq_start, turn_seq_end, evidence, stability, confidence) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (user_id, kind, content, source, conv_id, seq_start, seq_end, evidence, stability, confidence),
    )
    row = cur.fetchone()
    return row[0] if row else 0

def _latest_digest_cur(cur, user_id: str) -> Optional[dict[str, Any]]:
    cur.execute(
        "SELECT content, created_at FROM user_preferences "
        "WHERE user_id=%s AND kind='digest' ORDER BY created_at DESC LIMIT 1",
        (user_id,),
    )
    row = cur.fetchone()
    return {"content": row[0], "created_at": row[1]} if row else None

def _upsert_digest_cur(cur, user_id: str, content: str) -> int:
    cur.execute(
        "SELECT id FROM user_preferences WHERE user_id=%s AND kind='digest' LIMIT 1",
        (user_id,),
    )
    row = cur.fetchone()
    if row:
        cur.execute(
            "UPDATE user_preferences SET content=%s, source='llm_digest' WHERE id=%s",
            (content, row[0]),
        )
        return row[0]
    return _pg_insert_cur(cur, user_id, "digest", content, "llm_digest")

def _observations_since_cur(cur, user_id: str, limit: int = 100) -> list[dict[str, Any]]:
    cur.execute(
        "SELECT content, created_at FROM user_preferences "
        "WHERE user_id=%s AND kind='observation' AND ("
        "  (SELECT max(created_at) FROM user_preferences WHERE user_id=%s AND kind='digest') IS NULL"
        "  OR created_at > (SELECT max(created_at) FROM user_preferences WHERE user_id=%s AND kind='digest')"
        ") ORDER BY created_at DESC LIMIT %s",
        (user_id, user_id, user_id, limit),
    )
    return [{"content": r[0], "created_at": r[1]} for r in cur.fetchall()]

def _pending_count_cur(cur, user_id: str) -> int:
    cur.execute(
        "SELECT COUNT(*) FROM user_preferences "
        "WHERE user_id=%s AND kind='observation' AND ("
        "  (SELECT max(created_at) FROM user_preferences WHERE user_id=%s AND kind='digest') IS NULL"
        "  OR created_at > (SELECT max(created_at) FROM user_preferences WHERE user_id=%s AND kind='digest')"
        ")",
        (user_id, user_id, user_id),
    )
    row = cur.fetchone()
    return row[0] if row else 0

# ---------- Core Async Operations ----------

async def llm_digest(user_id: str, prev: Optional[dict[str, Any]], obs: list[dict[str, Any]]) -> str:
    if not obs and not prev:
        raise RuntimeError("nothing to digest")
    prev_txt = prev["content"] if prev else "(none)"
    obs_txt = "\n".join(f"- {o['content']}" for o in obs[:100])
    for attempt in range(2):
        resp = await http_json(
            CFG["llm_url"],
            {
                "model": CFG["llm_model"],
                "messages": [
                    {"role": "system", "content": DIGEST_SYS},
                    {
                        "role": "user",
                        "content": (
                            f"PREVIOUS DIGEST:\n{prev_txt}\n\n"
                            f"RAW OBSERVATIONS ({len(obs)}):\n{obs_txt}\n\n"
                            "Write the updated digest now."
                            + ("\nNOTE: keep internal reasoning under 80 tokens." if attempt else "")
                        ),
                    },
                ],
                "temperature": 0.2,
                "max_tokens": 1500,
            },
        )
        msg = resp["choices"][0]["message"]
        text = (msg.get("content") or "").strip()
        if len(text) >= 20:
            return text
        if len((msg.get("reasoning_content") or "").strip()) < 20:
            raise RuntimeError("digest generation produced no usable output")
    raise RuntimeError("digest generation produced no usable output after retry")

async def _refresh_digest_internal(user_id: str) -> dict[str, Any]:
    with pg_session() as cur:
        prev = _latest_digest_cur(cur, user_id)
        obs = _observations_since_cur(cur, user_id)

    text = await llm_digest(user_id, prev, obs)
    dense_vec, sparse_vec = await encode_hybrid(text)
    await q_delete(user_id, "digest")
    await q_add(text, dense_vec, sparse_vec, user_id, "digest", "llm_digest")

    with pg_session() as cur:
        pid = _upsert_digest_cur(cur, user_id, text)
    return {"status": "refreshed", "digest": text, "pg_id": pid}

async def async_init() -> dict[str, Any]:
    with pg_session() as cur:
        _pg_init_cur(cur)
    q_status = await q_init()
    return {"qdrant_collection": q_status, "pg": "ok"}

async def async_migrate_hybrid() -> dict[str, Any]:
    """Drop old single-vector `user_preferences` collection, recreate with dense+sparse, and re-index from PG."""
    col = CFG["collection"]
    st = await _q_status()
    if st != "missing":
        await http_json(f"{CFG['qdrant']}/collections/{col}", method="DELETE")

    q_status = await q_init()

    with pg_session() as cur:
        cur.execute(
            """
            SELECT id, user_id, kind, content, source, created_at,
                   conversation_id, turn_seq_start, turn_seq_end, evidence, stability, confidence
            FROM user_preferences
            ORDER BY id ASC
            """
        )
        rows = cur.fetchall()

    migrated = 0
    for r in rows:
        (
            pg_id, user_id, kind, content, source, created_at,
            conv_id, seq_start, seq_end, evidence, stability, confidence
        ) = r
        if not content or not content.strip():
            continue

        dense_vec, sparse_vec = await encode_hybrid(content)
        pid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"user-pref:{pg_id}"))
        extra = {
            "pg_id": pg_id,
            "stability": stability or "stable",
            "confidence": float(confidence) if confidence is not None else None,
            "conversation_id": conv_id,
            "turn_seq_start": seq_start,
            "turn_seq_end": seq_end,
            "evidence": evidence,
            "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else str(created_at),
        }
        await q_add(
            text=content,
            dense_vec=dense_vec,
            sparse_vec=sparse_vec,
            user_id=user_id,
            kind=kind,
            source=source or "memory_store",
            extra=extra,
            point_id=pid,
        )
        migrated += 1

    return {
        "status": "migrated",
        "collection": col,
        "qdrant_status": q_status,
        "points_reindexed": migrated,
    }

async def async_add(
    text: str,
    user: str = "zakk",
    source: str = "manual",
    no_refresh: bool = False,
    stability: str = "stable",
    confidence: Optional[float] = None,
    evidence: Optional[str] = None,
    conv_id: Optional[str] = None,
    seq_start: Optional[int] = None,
    seq_end: Optional[int] = None,
    dedup: bool = False,
    dedup_threshold: float = 0.92,
) -> dict[str, Any]:
    dense_vec, sparse_vec = await encode_hybrid(text)

    if dedup:
        hits = await q_search_dense(dense_vec, limit=1, user_id=user, kind="observation")
        if hits and hits[0].get("score", 0) > dedup_threshold:
            return {
                "status": "dedup_skip",
                "score": round(hits[0]["score"], 4),
                "matched": (hits[0].get("payload") or {}).get("text", "")[:120],
            }

    with pg_session() as cur:
        pg_id = _pg_insert_cur(
            cur,
            user,
            "observation",
            text,
            source,
            conv_id=conv_id,
            seq_start=seq_start,
            seq_end=seq_end,
            evidence=evidence,
            stability=stability,
            confidence=confidence,
        )
        pending = _pending_count_cur(cur, user)

    extra = {
        "pg_id": pg_id,
        "stability": stability,
        "confidence": confidence,
        "conversation_id": conv_id,
        "turn_seq_start": seq_start,
        "turn_seq_end": seq_end,
        "evidence": evidence,
    }
    pid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"user-pref:{pg_id}"))
    await q_add(text, dense_vec, sparse_vec, user, "observation", source, extra=extra, point_id=pid)

    out: dict[str, Any] = {
        "status": "stored",
        "id": pid,
        "pg_id": pg_id,
        "pending_since_digest": pending,
    }
    if not no_refresh and pending >= CFG["auto_refresh_trigger"]:
        out["digest"] = await _refresh_digest_internal(user)
    return out

async def async_recall(
    query: str,
    user: str = "zakk",
    top_k: int = 5,
    candidates: int = 20,
) -> dict[str, Any]:
    dense_vec, sparse_vec = await encode_hybrid(query)
    cands = await q_search_hybrid(dense_vec, sparse_vec, limit=candidates, user_id=user)
    docs = [
        {
            "text": p["payload"].get("text", ""),
            "kind": p["payload"].get("kind", ""),
            "created_at": p["payload"].get("created_at"),
            "stability": p["payload"].get("stability"),
            "confidence": p["payload"].get("confidence"),
            "conversation_id": p["payload"].get("conversation_id"),
            "evidence": p["payload"].get("evidence"),
        }
        for p in cands
    ]
    docs = (await rerank(query, docs))[:top_k]

    with pg_session() as cur:
        prev = _latest_digest_cur(cur, user)

    stale = True
    if prev:
        dt = prev["created_at"]
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        stale = (datetime.now(timezone.utc) - dt).days >= CFG["digest_stale_days"]

    out: dict[str, Any] = {
        "query": query,
        "results": [
            {
                "text": d["text"],
                "kind": d["kind"],
                "rerank_score": d.get("rerank_score"),
                "created_at": d.get("created_at"),
                "stability": d.get("stability"),
                "confidence": d.get("confidence"),
                "conversation_id": d.get("conversation_id"),
                "evidence": d.get("evidence"),
            }
            for d in docs
        ],
        "digest_stale": stale,
    }
    if prev and not stale:
        out["digest"] = prev["content"]
    return out

async def async_digest(user: str = "zakk", force: bool = False) -> dict[str, Any]:
    if not force:
        with pg_session() as cur:
            prev = _latest_digest_cur(cur, user)
            pending = _pending_count_cur(cur, user)
        if prev and pending < CFG["auto_refresh_trigger"]:
            return {
                "status": "skipped",
                "reason": "below trigger",
                "pending": pending,
                "trigger": CFG["auto_refresh_trigger"],
            }
    return await _refresh_digest_internal(user)

async def async_list(
    user: str = "zakk",
    kind: Optional[str] = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    with pg_session() as cur:
        sel = (
            "SELECT id, kind, content, source, created_at, stability, confidence, "
            "conversation_id, evidence FROM user_preferences"
        )
        if kind:
            cur.execute(
                sel + " WHERE user_id=%s AND kind=%s ORDER BY created_at DESC LIMIT %s",
                (user, kind, limit),
            )
        else:
            cur.execute(
                sel + " WHERE user_id=%s ORDER BY created_at DESC LIMIT %s",
                (user, limit),
            )
        rows = cur.fetchall()

    return [
        {
            "id": r[0],
            "kind": r[1],
            "content": r[2],
            "source": r[3],
            "created_at": str(r[4]),
            "stability": r[5],
            "confidence": r[6],
            "conversation_id": r[7],
            "evidence": (r[8][:120] + "…") if r[8] and len(r[8]) > 120 else r[8],
        }
        for r in rows
    ]

async def async_stats(user: str = "zakk") -> dict[str, Any]:
    with pg_session() as cur:
        cur.execute(
            "SELECT kind, COUNT(*) FROM user_preferences WHERE user_id=%s GROUP BY kind",
            (user,),
        )
        counts = {r[0]: r[1] for r in cur.fetchall()}
        prev = _latest_digest_cur(cur, user)
        pending = counts.get("observation", 0) if not prev else _pending_count_cur(cur, user)

    return {
        "user": user,
        "counts": counts,
        "pending_since_digest": pending,
        "last_digest": None if not prev else str(prev["created_at"]),
    }

async def async_promote(pg_id: int) -> dict[str, Any]:
    with pg_session() as cur:
        cur.execute(
            "SELECT content, user_id FROM user_preferences WHERE id=%s AND kind='observation'",
            (pg_id,),
        )
        row = cur.fetchone()
        if row is None:
            return {"error": f"no observation with pg id {pg_id}"}
        content, user_id = row
        cur.execute(
            "UPDATE user_preferences SET stability='stable', confidence=1.0 WHERE id=%s",
            (pg_id,),
        )

    scroll = await http_json(
        f"{CFG['qdrant']}/collections/{CFG['collection']}/points/scroll",
        {
            "limit": 5,
            "with_payload": False,
            "filter": {
                "must": [
                    {"key": "user_id", "match": {"value": user_id}},
                    {"key": "kind", "match": {"value": "observation"}},
                    {"key": "text", "match": {"value": content}},
                ]
            },
        },
    )
    points = scroll.get("result", {}).get("points", [])
    pid = points[0]["id"] if points else None

    if pid:
        await http_json(
            f"{CFG['qdrant']}/collections/{CFG['collection']}/points/payload",
            {"points": [pid], "payload": {"stability": "stable", "confidence": 1.0}},
        )

    return {"status": "promoted", "pg_id": pg_id, "qdrant_point": pid}

# ---------- CLI Entrypoint ----------

async def _run_cli(args) -> Any:
    try:
        if args.cmd == "init":
            return await async_init()
        if args.cmd == "migrate":
            return await async_migrate_hybrid()
        if args.cmd == "add":
            return await async_add(args.text, user=args.user, source=args.source, no_refresh=args.no_refresh)
        if args.cmd == "recall":
            return await async_recall(args.query, user=args.user, top_k=args.top_k, candidates=args.candidates)
        if args.cmd == "digest":
            return await async_digest(user=args.user, force=args.force)
        if args.cmd == "list":
            return await async_list(user=args.user, kind=args.kind, limit=args.limit)
        if args.cmd == "stats":
            return await async_stats(user=args.user)
        if args.cmd == "promote":
            return await async_promote(pg_id=args.pg_id)
    finally:
        if _HTTP_CLIENT and not _HTTP_CLIENT.is_closed:
            await _HTTP_CLIENT.aclose()

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="create collection + tables")
    sub.add_parser("migrate", help="recreate Qdrant collection with named dense+sparse vectors & backfill from PG")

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
    try:
        result = asyncio.run(_run_cli(args))
        print(json.dumps(result, default=str))
    except Exception as e:
        print(json.dumps({"error": f"{type(e).__name__}: {e}"}))
        sys.exit(1)

if __name__ == "__main__":
    main()
