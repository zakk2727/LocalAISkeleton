---
name: knowledge-memory
description: >
  Use this skill to search the static knowledge base (`kb_search`), ingest new
  reference docs (`kb_ingest_path`), recall past conversation turns and tool
  results (`episodic_memory_recall`), and store or retrieve ARIA's operational
  rules and tool habits (`agent_pref_add`, `agent_pref_recall`). Trigger before
  answering architecture/reference questions, before complex SQL/file/system
  workflows, when recalling prior sessions, or when a self-correction should
  become a permanent agent rule. Do not use for Zakk's personal preferences
  (use the `user-memory` skill instead).
version: 1.0.0
allowed_tools:
  - agent_pref_add
  - agent_pref_recall
  - episodic_memory_recall
  - kb_ingest_path
  - kb_search
---

# Knowledge Base, Episodic Memory & Agent Preferences SOP

Manage ARIA's three hybrid (dense `bge-m3` + sparse BM25/IDF + `bge-reranker-large`)
Qdrant collections via `tools/knowledge_memory.py`:
- **`knowledge_base`**: Static platform architecture, service URLs, manuals, and reference docs.
- **`agent_memory`**: Episodic turns and tool outputs indexed asynchronously after each turn.
- **`agent_preferences`**: ARIA's learned operational heuristics, tool rules, and workflow constraints.

## 1. Knowledge Lookup Order
Before searching the open web (`web_search` / `search_wikipedia`), check local memory in order:
1. **`agent_pref_recall(query)`**: Check if a learned tool rule or workflow constraint applies.
2. **`kb_search(query)`**: Check static platform docs, mesh endpoints, and ingested manuals.
3. **`episodic_memory_recall(query)`**: Check prior sessions for past fixes, commands, or outcomes.
4. Fall back to `web_search` or `search_wikipedia` only when local collections lack the answer.

## 2. Storing Agent Rules (`agent_pref_add`)
Call `agent_pref_add(text, category=...)` when:
1. Zakk explicitly instructs ARIA to always or never follow an operational pattern ("always check X before Y").
2. A tool failure or debugging session uncovers a reusable rule that prevents future mistakes.

Categories:
- `tool_rule`: SQL, file editing, Docker, or MCP tool preconditions.
- `workflow`: Multi-step execution patterns, context hygiene, or sub-agent delegation rules.
- `style`: Output formatting or TTS/HUD presentation conventions.
- `recovery`: Failure handling and fallback patterns.

Do NOT store Zakk's personal facts or hardware specs here — route those to `memory_add` (`user-memory`).

## 3. Ingesting Reference Docs (`kb_ingest_path`)
- Store static Markdown/text guides in `/ai-platform/data/knowledge_base/` and call `kb_ingest_path(target_path, domain=...)`.
- Re-running `kb_ingest_path` on a directory is safe and idempotent: unchanged chunks are skipped via SHA-256 hash comparison unless `force=True`.

## 4. Guardrails
- Keep `agent_pref_add` entries atomic: one concise rule per call.
- Never write directly to Qdrant or the `agent_preferences` / `kb_chunks` Postgres tables via `pg_query`; always use these MCP tools.
- When citing `kb_search` or `episodic_memory_recall` results, verify file paths or commands before executing destructive actions.

## Sub-Domain Filtering & Reference Ingestion
- **Hierarchical Filtering (`kb_search` / `kb_ingest_path`):** Always pass `domain` and, when narrowing scope, `sub_domain` (e.g., `domain="code", sub_domain="general"` or `domain="reference", sub_domain="wikipedia"`). When ingesting a directory with `sub_domain="general"`, subdirectories are auto-inferred as `sub_domain` names.
- **Format-Aware Chunking:** `kb_ingest_path` automatically uses AST function/class boundaries for `.py`, top-level keys for `.yml`/`.yaml`/`.ini`/`.toml`, and code-fence-preserving recursive splitting for `.md`/`.txt` (default `chunk_size=900, overlap=150`).
- **Opt-In External Ingestion:** Neither `search_wikipedia` nor `web_search` ingests into Qdrant automatically. Use `wiki_ingest_article(query, domain="reference", sub_domain="wikipedia")` (or `save_to_kb=True` on `search_wikipedia` / `web_fetch_url`) only when persisting durable reference material.
