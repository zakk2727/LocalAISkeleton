#!/usr/bin/env python3
"""knowledge_memory.py — Hybrid (dense + sparse) Qdrant & Postgres memory engine.

Collections managed:
  - agent_preferences : ARIA's operational heuristics, tool rules, and learned habits
  - agent_memory      : Episodic conversation turns & tool outputs (async background indexed)
  - knowledge_base    : Static reference docs, mesh architecture, manuals, and code docs

Vector Pipeline:
  1. Dense (bge-m3, 1024d, Cosine) + Sparse (hashed BM25 TF + Qdrant server-side IDF)
  2. Qdrant `/points/query` Reciprocal Rank Fusion (RRF) prefetch
  3. Cross-encoder reranking via `bge-reranker-large`
"""
import argparse
import asyncio
import hashlib
import json
import math
import os
import re
import sys
import uuid
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
import psycopg2
from dotenv import load_dotenv

_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(_ROOT / ".env")

CFG = {
    "embed_url": os.environ.get("EMB_URL", "http://llama-cpp-embedding:8082/v1/embeddings"),
    "rerank_url": os.environ.get("RR_URL", "http://llama-cpp-reranker:8083/v1/rerank"),
    "qdrant": os.environ.get("QDRANT_URL", "http://qdrant:6333"),
    "pg": dict(
        host=os.getenv("PG_HOST"),
        port=int(os.environ.get("PG_PORT", "5432")),
        dbname=os.getenv("PG_DB"),
        user=os.getenv("PG_USER"),
        password=os.getenv("PG_PASS"),
    ),
    "collections": {
        "agent_preferences": os.environ.get("KM_AGENT_PREFS_COL", "agent_preferences"),
        "agent_memory": os.environ.get("KM_AGENT_MEM_COL", "agent_memory"),
        "knowledge_base": os.environ.get("KM_KB_COL", "knowledge_base"),
    },
    "embed_model": "bge-m3",
    "rerank_model": "bge-reranker-large",
    "dims": 1024,
    "sparse_vocab_mod": 2**20,  # 1,048,576 hash buckets for collision-resistant BM25
    "kb_root": str(_ROOT / "data" / "knowledge_base"),
}

_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "for", "if", "in",
    "into", "is", "it", "no", "not", "of", "on", "or", "such", "that", "the",
    "their", "then", "there", "these", "they", "this", "to", "was", "will", "with",
})

_TOKEN_RE = re.compile(r"[a-z0-9_./:-]{2,}")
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
    """Deterministic sublinear-TF sparse vector for Qdrant server-side IDF."""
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
        # BM25-style saturated term frequency; Qdrant applies corpus IDF automatically
        weight = (tf * (k1 + 1.0)) / (tf + k1)
        h = int.from_bytes(hashlib.blake2b(tok.encode("utf-8"), digest_size=4).digest(), "little") % mod
        bucket_weights[h] = bucket_weights.get(h, 0.0) + round(weight, 4)

    sorted_items = sorted(bucket_weights.items())
    return {
        "indices": [idx for idx, _ in sorted_items],
        "values": [val for _, val in sorted_items],
    }


async def embed_dense(texts: str | list[str]) -> list[list[float]]:
    if isinstance(texts, str):
        texts = [texts]
    data = await http_json(
        CFG["embed_url"],
        {"model": CFG["embed_model"], "input": texts, "dimensions": CFG["dims"]},
    )
    return [p["embedding"] for p in data["data"]]


async def encode_hybrid(text: str) -> tuple[list[float], dict[str, list]]:
    dense = (await embed_dense(text))[0]
    sparse = encode_sparse(text)
    return dense, sparse


async def rerank(query: str, docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not docs:
        return []
    ## bge-reranker-large (XLM-R) has a hard 512-token limit for (query + passage + 4 special tokens).
    # URLs/code/paths tokenize densely (~2.2 chars/token), so cap combined length at 950 chars (~420 tokens max).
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



# ---------- Qdrant Hybrid Collection & Query Helpers ----------

async def _ensure_hybrid_collection(col_name: str, payload_indexes: list[tuple[str, str]]) -> str:
    client = get_http_client()
    resp = await client.get(f"{CFG['qdrant']}/collections/{col_name}")
    if resp.status_code == 404:
        await http_json(
            f"{CFG['qdrant']}/collections/{col_name}",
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
        for field_name, field_schema in payload_indexes:
            await http_json(
                f"{CFG['qdrant']}/collections/{col_name}/index",
                {"field_name": field_name, "field_schema": field_schema},
                method="PUT",
            )
    elif resp.status_code >= 400:
        resp.raise_for_status()
    return "ready"


async def q_upsert_hybrid(
    col_name: str,
    point_id: str,
    dense_vec: list[float],
    sparse_vec: dict[str, list],
    payload: dict[str, Any],
) -> str:
    await http_json(
        f"{CFG['qdrant']}/collections/{col_name}/points",
        {
            "wait": True,
            "points": [
                {
                    "id": point_id,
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
    return point_id


async def q_hybrid_query(
    col_name: str,
    query: str,
    limit: int = 20,
    must_filters: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    dense_vec, sparse_vec = await encode_hybrid(query)
    body: dict[str, Any] = {
        "prefetch": [
            {"query": dense_vec, "using": "dense", "limit": limit},
            {"query": sparse_vec, "using": "sparse", "limit": limit},
        ],
        "query": {"fusion": "rrf"},
        "limit": limit,
        "with_payload": True,
    }
    if must_filters:
        body["filter"] = {"must": must_filters}

    res = await http_json(f"{CFG['qdrant']}/collections/{col_name}/points/query", body)
    return res.get("result", {}).get("points", [])


# ---------- Postgres Schema Init ----------

def _pg_init_cur(cur) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS agent_preferences (
            id SERIAL PRIMARY KEY,
            agent_id TEXT NOT NULL DEFAULT 'aria_core',
            category TEXT NOT NULL DEFAULT 'workflow',
            content TEXT NOT NULL,
            stability TEXT NOT NULL DEFAULT 'stable' CHECK (stability IN ('stable', 'transient')),
            confidence NUMERIC(3,2) DEFAULT 1.00,
            source_session_id TEXT,
            qdrant_id TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )""")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_ap_agent_cat ON agent_preferences(agent_id, category)")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS kb_chunks (
            id BIGSERIAL PRIMARY KEY,
            doc_id TEXT NOT NULL,
            source_path TEXT NOT NULL,
            section_title TEXT,
            chunk_index INT NOT NULL,
            domain TEXT NOT NULL DEFAULT 'general',
            content TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            qdrant_id TEXT NOT NULL,
            ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (source_path, chunk_index)
        )""")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_kb_domain ON kb_chunks(domain)")


async def async_init() -> dict[str, Any]:
    with pg_session() as cur:
        _pg_init_cur(cur)

    cols = CFG["collections"]
    res = {
        "pg": "ok",
        cols["agent_preferences"]: await _ensure_hybrid_collection(
            cols["agent_preferences"],
            [("agent_id", "keyword"), ("category", "keyword"), ("stability", "keyword")],
        ),
        cols["agent_memory"]: await _ensure_hybrid_collection(
            cols["agent_memory"],
            [
                ("session_id", "keyword"),
                ("user_id", "keyword"),
                ("role", "keyword"),
                ("agent_role", "keyword"),
                ("timestamp_epoch", "integer"),
            ],
        ),
        cols["knowledge_base"]: await _ensure_hybrid_collection(
            cols["knowledge_base"],
            [("domain", "keyword"), ("doc_id", "keyword"), ("source_path", "keyword")],),}
    
    return res

# ---------- 1. Agent Preferences API ----------

async def agent_pref_add(
    text: str,
    category: str = "workflow",
    agent_id: str = "aria_core",
    stability: str = "stable",
    confidence: float = 1.0,
    source_session_id: Optional[str] = None,
    dedup_threshold: float = 0.92,
) -> dict[str, Any]:
    col = CFG["collections"]["agent_preferences"]
    dense_vec, sparse_vec = await encode_hybrid(text)

    # Dense deduplication check within same agent_id
    dup_res = await http_json(
        f"{CFG['qdrant']}/collections/{col}/points/query",
        {
            "query": dense_vec,
            "using": "dense",
            "limit": 1,
            "with_payload": True,
            "filter": {"must": [{"key": "agent_id", "match": {"value": agent_id}}]},
        },
    )
    hits = dup_res.get("result", {}).get("points", [])
    if hits and hits[0].get("score", 0.0) > dedup_threshold:
        return {
            "status": "dedup_skip",
            "score": round(hits[0]["score"], 4),
            "matched": (hits[0].get("payload") or {}).get("text", "")[:140],
        }

    pid = str(uuid.uuid4())
    payload = {
        "agent_id": agent_id,
        "category": category,
        "text": text,
        "stability": stability,
        "confidence": confidence,
        "source_session_id": source_session_id,
        "created_at": now_iso(),
    }
    await q_upsert_hybrid(col, pid, dense_vec, sparse_vec, payload)

    with pg_session() as cur:
        cur.execute(
            "INSERT INTO agent_preferences "
            "(agent_id, category, content, stability, confidence, source_session_id, qdrant_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (agent_id, category, text, stability, confidence, source_session_id, pid),
        )
        row = cur.fetchone()
        pg_id = row[0] if row else None

    return {"status": "stored", "id": pid, "pg_id": pg_id, "agent_id": agent_id, "category": category}


async def agent_pref_recall(
    query: str,
    agent_id: str = "aria_core",
    category: Optional[str] = None,
    top_k: int = 5,
    candidates: int = 20,
) -> dict[str, Any]:
    col = CFG["collections"]["agent_preferences"]
    filters = [{"key": "agent_id", "match": {"value": agent_id}}]
    if category:
        filters.append({"key": "category", "match": {"value": category}})

    raw = await q_hybrid_query(col, query, limit=candidates, must_filters=filters)
    docs = [
        {
            "text": (p.get("payload") or {}).get("text", ""),
            "category": (p.get("payload") or {}).get("category"),
            "stability": (p.get("payload") or {}).get("stability"),
            "confidence": (p.get("payload") or {}).get("confidence"),
            "created_at": (p.get("payload") or {}).get("created_at"),
        }
        for p in raw
    ]
    ranked = (await rerank(query, docs))[:top_k]
    return {"query": query, "agent_id": agent_id, "results": ranked}


# ---------- 2. Episodic Agent Memory API (Turn Indexing & Recall) ----------

async def index_agent_turn(
    msg_id: str,
    session_id: str,
    role: str,
    content: str,
    turn_seq: int,
    user_id: str = "zakk",
    agent_role: str = "aria_core",
    model: Optional[str] = None,
    reasoning: Optional[str] = None,
    tool_calls: Optional[list[dict[str, Any]]] = None,
    tool_name: Optional[str] = None,
    topic_tags: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Index a single conversation turn or tool result into Qdrant `agent_memory`."""
    clean_content = (content or "").strip()
    if not clean_content and not tool_calls:
        return {"status": "skipped", "reason": "empty_turn"}

    parts = [f"[{role.upper()}]"]
    if tool_name:
        parts.append(f"(tool: {tool_name})")
    if clean_content:
        parts.append(clean_content)
    if tool_calls:
        tc_summary = ", ".join(
            f"{tc.get('function', {}).get('name', tc.get('name', 'tool'))}"
            for tc in tool_calls
        )
        parts.append(f"Tool calls invoked: {tc_summary}")
    if reasoning and len(clean_content) < 400:
        parts.append(f"Reasoning: {reasoning[:600]}")

    searchable_text = "\n".join(parts)[:8000]
    dense_vec, sparse_vec = await encode_hybrid(searchable_text)

    now_dt = datetime.now(timezone.utc)
    point_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"aria-turn:{msg_id}"))
    payload = {
        "msg_id": msg_id,
        "session_id": session_id,
        "user_id": user_id,
        "role": role,
        "agent_role": agent_role,
        "turn_seq": turn_seq,
        "model": model,
        "tool_name": tool_name,
        "has_tool_calls": bool(tool_calls),
        "topic_tags": topic_tags or [],
        "text": searchable_text,
        "created_at": now_dt.isoformat(),
        "timestamp_epoch": int(now_dt.timestamp()),
    }

    col = CFG["collections"]["agent_memory"]
    await q_upsert_hybrid(col, point_id, dense_vec, sparse_vec, payload)
    return {"status": "indexed", "point_id": point_id, "session_id": session_id, "turn_seq": turn_seq}


async def episodic_memory_recall(
    query: str,
    session_id: Optional[str] = None,
    role: Optional[str] = None,
    user_id: str = "zakk",
    top_k: int = 8,
    candidates: int = 25,
) -> dict[str, Any]:
    col = CFG["collections"]["agent_memory"]
    filters: list[dict[str, Any]] = [{"key": "user_id", "match": {"value": user_id}}]
    if session_id:
        filters.append({"key": "session_id", "match": {"value": session_id}})
    if role:
        filters.append({"key": "role", "match": {"value": role}})

    raw = await q_hybrid_query(col, query, limit=candidates, must_filters=filters)
    docs = [
        {
            "text": (p.get("payload") or {}).get("text", ""),
            "session_id": (p.get("payload") or {}).get("session_id"),
            "role": (p.get("payload") or {}).get("role"),
            "turn_seq": (p.get("payload") or {}).get("turn_seq"),
            "tool_name": (p.get("payload") or {}).get("tool_name"),
            "created_at": (p.get("payload") or {}).get("created_at"),
        }
        for p in raw
    ]
    ranked = (await rerank(query, docs))[:top_k]
    return {"query": query, "results": ranked}


# ---------- 3. Static Knowledge Base API ----------

def _chunk_markdown_or_text(text: str, chunk_size: int = 1200, overlap: int = 200) -> list[dict[str, Any]]:
    """Heading-aware splitter that preserves section titles across chunks."""
    lines = text.splitlines()
    sections: list[tuple[str, list[str]]] = []
    current_title = "Overview"
    buf: list[str] = []

    for line in lines:
        if line.startswith(("# ", "## ", "### ")):
            if buf:
                sections.append((current_title, buf))
                buf = []
            current_title = line.lstrip("#").strip()
        buf.append(line)
    if buf:
        sections.append((current_title, buf))

    chunks: list[dict[str, Any]] = []
    for title, sec_lines in sections:
        sec_text = "\n".join(sec_lines).strip()
        if not sec_text:
            continue
        start = 0
        while start < len(sec_text):
            end = min(len(sec_text), start + chunk_size)
            slice_txt = sec_text[start:end].strip()
            if slice_txt:
                chunks.append({"section_title": title, "text": slice_txt})
            if end >= len(sec_text):
                break
            start = max(start + 1, end - overlap)
    return chunks


async def kb_ingest_path(
    target_path: str,
    domain: str = "general",
    chunk_size: int = 1200,
    overlap: int = 200,
    force: bool = False,
) -> dict[str, Any]:
    """Ingest a file or directory into `knowledge_base` (skips unchanged chunks via SHA-256)."""
    p = Path(target_path)
    if not p.exists():
        return {"error": f"Path does not exist: {target_path}"}

    allowed_exts = {".md", ".txt", ".py", ".json", ".yml", ".yaml", ".sh", ".sql", ".ini", ".toml"}
    files = [p] if p.is_file() else [
        f for f in sorted(p.rglob("*"))
        if f.is_file() and f.suffix.lower() in allowed_exts
    ]

    col = CFG["collections"]["knowledge_base"]
    ingested = 0
    skipped = 0

    for fp in files:
        raw_text = fp.read_text(encoding="utf-8", errors="replace")
        rel_path = str(fp)
        doc_id = hashlib.sha256(rel_path.encode("utf-8")).hexdigest()[:16]
        chunks = _chunk_markdown_or_text(raw_text, chunk_size=chunk_size, overlap=overlap)

        for idx, ch in enumerate(chunks):
            chunk_text = f"[{fp.name} | {ch['section_title']}]\n{ch['text']}"
            c_hash = hashlib.sha256(chunk_text.encode("utf-8")).hexdigest()

            with pg_session() as cur:
                cur.execute(
                    "SELECT content_hash, qdrant_id FROM kb_chunks WHERE source_path=%s AND chunk_index=%s",
                    (rel_path, idx),
                )
                existing = cur.fetchone()

            if existing and existing[0] == c_hash and not force:
                skipped += 1
                continue

            pid = existing[1] if existing else str(uuid.uuid5(uuid.NAMESPACE_URL, f"kb:{rel_path}:{idx}"))
            dense_vec, sparse_vec = await encode_hybrid(chunk_text)
            payload = {
                "doc_id": doc_id,
                "source_path": rel_path,
                "section_title": ch["section_title"],
                "chunk_index": idx,
                "domain": domain,
                "content_hash": c_hash,
                "text": chunk_text,
                "ingested_at": now_iso(),
            }
            await q_upsert_hybrid(col, pid, dense_vec, sparse_vec, payload)

            with pg_session() as cur:
                cur.execute(
                    """
                    INSERT INTO kb_chunks
                        (doc_id, source_path, section_title, chunk_index, domain, content, content_hash, qdrant_id, ingested_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())
                    ON CONFLICT (source_path, chunk_index) DO UPDATE SET
                        section_title = EXCLUDED.section_title,
                        domain = EXCLUDED.domain,
                        content = EXCLUDED.content,
                        content_hash = EXCLUDED.content_hash,
                        qdrant_id = EXCLUDED.qdrant_id,
                        ingested_at = now()
                    """,
                    (doc_id, rel_path, ch["section_title"], idx, domain, chunk_text, c_hash, pid),
                )
            ingested += 1

    return {
        "status": "ok",
        "files_scanned": len(files),
        "chunks_ingested": ingested,
        "chunks_unchanged_skipped": skipped,
        "domain": domain,
    }


async def kb_search(
    query: str,
    domain: Optional[str] = None,
    top_k: int = 6,
    candidates: int = 20,
) -> dict[str, Any]:
    col = CFG["collections"]["knowledge_base"]
    filters = [{"key": "domain", "match": {"value": domain}}] if domain else None
    raw = await q_hybrid_query(col, query, limit=candidates, must_filters=filters)
    docs = [
        {
            "text": (p.get("payload") or {}).get("text", ""),
            "source_path": (p.get("payload") or {}).get("source_path"),
            "section_title": (p.get("payload") or {}).get("section_title"),
            "chunk_index": (p.get("payload") or {}).get("chunk_index"),
            "domain": (p.get("payload") or {}).get("domain"),
        }
        for p in raw
    ]
    ranked = (await rerank(query, docs))[:top_k]
    return {"query": query, "results": ranked}

async def backfill_episodic_memory(
    session_id: Optional[str] = None,
    limit: Optional[int] = None,
    concurrency: int = 2,
    skip_existing: bool = True,
) -> dict[str, Any]:
    """Backfill historical Postgres `conversation_turns` into Qdrant `agent_memory`."""
    col = CFG["collections"]["agent_memory"]

    # Fetch existing point IDs from Qdrant if skip_existing is enabled
    existing_ids: set[str] = set()
    if skip_existing:
        next_offset = None
        while True:
            scroll_body: dict[str, Any] = {"limit": 500, "with_payload": False, "with_vector": False}
            if session_id:
                scroll_body["filter"] = {"must": [{"key": "session_id", "match": {"value": session_id}}]}
            if next_offset is not None:
                scroll_body["offset"] = next_offset
            res = await http_json(f"{CFG['qdrant']}/collections/{col}/points/scroll", scroll_body)
            result_obj = res.get("result", {})
            for pt in result_obj.get("points", []):
                existing_ids.add(str(pt["id"]))
            next_offset = result_obj.get("next_page_offset")
            if next_offset is None:
                break

    with pg_session() as cur:
        query = """
            SELECT
                ct.id,
                ct.msg_id,
                ct.session_id,
                ct.seq,
                ct.role,
                ct.content,
                ct.reasoning,
                ct.tool_calls,
                ct.model,
                ct.created_at,
                COALESCE(c.user_id, 'zakk') AS user_id
            FROM conversation_turns ct
            LEFT JOIN conversations c ON c.session_id = ct.session_id
            WHERE ct.role IN ('user', 'assistant', 'tool')
              AND (COALESCE(ct.content, '') <> '' OR ct.tool_calls IS NOT NULL)
        """
        params: list[Any] = []
        if session_id:
            query += " AND ct.session_id = %s"
            params.append(session_id)
        query += " ORDER BY ct.created_at ASC NULLS LAST, ct.id ASC"
        if limit:
            query += " LIMIT %s"
            params.append(limit)
        cur.execute(query, tuple(params))
        rows = cur.fetchall()

    sem = asyncio.Semaphore(max(1, concurrency))
    stats = {"scanned": len(rows), "indexed": 0, "skipped_existing": 0, "skipped_empty": 0, "errors": 0}

    async def _process_row(row: tuple) -> None:
        (
            row_id, msg_id, sess_id, seq, role, content,
            reasoning, tool_calls, model, created_at, user_id
        ) = row

        # Fallback deterministic msg_id for legacy rows where msg_id is NULL
        effective_msg_id = msg_id or f"pg-row-{row_id}"
        point_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"aria-turn:{effective_msg_id}"))

        if skip_existing and point_id in existing_ids:
            stats["skipped_existing"] += 1
            return

        if isinstance(tool_calls, str):
            try:
                tool_calls = json.loads(tool_calls)
            except Exception:
                tool_calls = None

        async with sem:
            try:
                res = await index_agent_turn(
                    msg_id=effective_msg_id,
                    session_id=sess_id,
                    role=role,
                    content=content or "",
                    turn_seq=seq or 0,
                    user_id=user_id or "zakk",
                    model=model,
                    reasoning=reasoning,
                    tool_calls=tool_calls if isinstance(tool_calls, list) else None,
                )
                if res.get("status") == "indexed":
                    # Preserve original historical timestamp if available
                    if created_at is not None:
                        dt = created_at if created_at.tzinfo else created_at.replace(tzinfo=timezone.utc)
                        await http_json(
                            f"{CFG['qdrant']}/collections/{col}/points/payload",
                            {
                                "points": [point_id],
                                "payload": {
                                    "created_at": dt.isoformat(),
                                    "timestamp_epoch": int(dt.timestamp()),
                                },
                            },
                        )
                    stats["indexed"] += 1
                else:
                    stats["skipped_empty"] += 1
            except Exception as exc:
                stats["errors"] += 1
                print(f"[KM-BACKFILL] Failed row {row_id} ({effective_msg_id}): {exc}", file=sys.stderr)

    # Process in chunks of 50 tasks so memory stays flat on large histories
    for i in range(0, len(rows), 50):
        batch = rows[i : i + 50]
        await asyncio.gather(*(_process_row(r) for r in batch))

    return {"status": "ok", "collection": col, **stats}


# ---------- CLI Entrypoint ----------

async def _run_cli(args) -> Any:
    try:
        if args.cmd == "init":
            return await async_init()
        if args.cmd == "agent-pref-add":
            return await agent_pref_add(args.text, category=args.category, agent_id=args.agent_id)
        if args.cmd == "agent-pref-recall":
            return await agent_pref_recall(args.query, agent_id=args.agent_id, category=args.category, top_k=args.top_k)
        if args.cmd == "episodic-recall":
            return await episodic_memory_recall(args.query, session_id=args.session_id, role=args.role, top_k=args.top_k)
        if args.cmd == "kb-ingest":
            return await kb_ingest_path(args.path, domain=args.domain, force=args.force)
        if args.cmd == "kb-search":
            return await kb_search(args.query, domain=args.domain, top_k=args.top_k)
        if args.cmd == "episodic-backfill":
            return await backfill_episodic_memory(
                session_id=args.session_id,
                limit=args.limit,
                concurrency=args.concurrency,
                skip_existing=not args.force,
            )
    finally:
        if _HTTP_CLIENT and not _HTTP_CLIENT.is_closed:
            await _HTTP_CLIENT.aclose()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="Create Qdrant hybrid collections + Postgres tables")

    p = sub.add_parser("agent-pref-add")
    p.add_argument("text")
    p.add_argument("--category", default="workflow")
    p.add_argument("--agent-id", default="aria_core")

    p = sub.add_parser("agent-pref-recall")
    p.add_argument("query")
    p.add_argument("--category", default=None)
    p.add_argument("--agent-id", default="aria_core")
    p.add_argument("--top-k", type=int, default=5)

    p = sub.add_parser("episodic-recall")
    p.add_argument("query")
    p.add_argument("--session-id", default=None)
    p.add_argument("--role", default=None)
    p.add_argument("--top-k", type=int, default=8)

    p = sub.add_parser("kb-ingest")
    p.add_argument("path")
    p.add_argument("--domain", default="general")
    p.add_argument("--force", action="store_true")

    p = sub.add_parser("kb-search")
    p.add_argument("query")
    p.add_argument("--domain", default=None)
    p.add_argument("--top-k", type=int, default=6)
    
    p = sub.add_parser("episodic-backfill", help="Backfill historical Postgres turns into agent_memory")
    p.add_argument("--session-id", default=None, help="Optional single session_id to backfill")
    p.add_argument("--limit", type=int, default=None, help="Optional max number of turns to process")
    p.add_argument("--concurrency", type=int, default=2, help="Concurrent embedding workers (default: 2)")
    p.add_argument("--force", action="store_true", help="Re-embed even if point already exists in Qdrant")


    args = ap.parse_args()
    try:
        result = asyncio.run(_run_cli(args))
        print(json.dumps(result, default=str))
    except Exception as e:
        print(json.dumps({"error": f"{type(e).__name__}: {e}"}))
        sys.exit(1)


if __name__ == "__main__":
    main()