---
name: user-memory
description: >
  Use this skill to store, recall, and summarize durable facts about the user:
  preferences, tools, conventions, project decisions, and environment facts.
  Trigger when the user states a stable preference or decision, when a task
  needs to know "what does the user usually do / prefer / run on", or when a
  digest of known user facts is requested, or when a transient user fact is
  confirmed and should be promoted to stable (memory_promote). Do not use for
  ephemeral chat context, transient task state, or general web knowledge.
version: 1.0.0
allowed_tools:
  - memory_add
  - memory_recall
  - memory_digest
  - memory_stats
  - memory_list
  - memory_promote
---

# User Memory SOP

Maintain a durable, user-scoped memory: raw observations in Qdrant + Postgres,
a periodically refreshed LLM digest, and two-stage retrieval
(bge-m3 recall -> bge-reranker-large rerank) via `tools/memory_store.py`.

## 1. When to Store
Call `memory_add(text, user="zakk")` when:
1. The user states a stable preference ("I prefer X", "always use Y").
2. A durable environment/stack fact is established (services, ports, conventions).
3. A project decision is made that should survive across sessions.

Do NOT store: one-off task chatter, guesses, secrets/tokens verbatim, or
content already present (check `memory_recall` first).

## 2. Execution Workflow
1. Before assuming anything about the user, call `memory_recall(query)` with a
   targeted query. Use returned `results` + fresh `digest` as ground truth.
   Results carry `stability`/`confidence`/provenance — apply section 3.
2. If `digest_stale` is true or no digest exists, call `memory_digest()`
   (respects auto-refresh trigger) or `memory_digest(force=True)` if urgent.
3. Store new durable facts with `memory_add(text, source="manual")`.
   The tool reports `pending_since_digest`; auto-digest fires at trigger 5.
4. Audit with `memory_stats()` (counts, last digest) or `memory_list(kind=...)`.

## 3. Stability, Confidence & Promotion
Every observation carries `stability` (`stable`|`transient`), `confidence`,
and provenance (`conversation_id`, `evidence`); `memory_recall` returns them
per result. Consumer rules:
- `stable` (user-explicit): trusted — act on it directly.
- `transient` with low confidence: hypothesis, not fact. Before acting, ask
  Zakk a clarifying question; do not assert it as truth.
- A `transient` fact that Zakk confirms: promote it with `memory_promote(pg_id)`
  (sets `stable` / confidence 1.0 in PG and syncs the Qdrant point).
- Never silently discard the stability/confidence fields from recall results.

## 4. Guardrails
- One atomic fact per `memory_add` call (no multi-fact paragraphs).
- Digest content is a summary, not ground truth: on conflict, trust recent
  `observation` results over the digest.
- Never edit PG/Qdrant directly; all writes go through the MCP tools.
- If a tool returns an error JSON, surface the error and retry once before
  falling back to `memory_stats` for state diagnosis.

## 5. Output Format (when reporting to the user)
```text
Memory status: X observations, Y pending since last digest (digest: <ts|none>)
Stored: <fact>
Recalled (top-k):
  1. <text> (score <rerank_score>)
```
