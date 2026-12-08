---
name: pg-safe-query
description: >
  Use this skill whenever a task needs data from the ai_platform Postgres
  database (postgres-sql-db:5432): listing tables, inspecting a table's
  schema, finding join paths, or running SQL. Enforces the
  inspect-before-query workflow so table and column names are never guessed.
  Do not use for Qdrant, Redis, or non-Postgres data sources.
version: 1.0.0
allowed_tools:
  - pg_list_tables
  - pg_describe_table
  - pg_fk_map
  - pg_query
---

# PG Safe Query Standard Operating Procedure

Ground rule: **never write SQL against a table you have not inspected this
session.** Names come from tool output, not memory.

## Workflow

1. **List** — `pg_list_tables` (optionally with a glob `pattern`) to confirm
   the table exists and see its name exactly.
2. **Describe** — `pg_describe_table <table>` before writing any SQL that
   touches it. The `columns` array in the response is the complete, exact
   column list. Use `pg_fk_map` when you need JOIN paths.
3. **Query** — `pg_query` with the SQL. Read mode is the default. Pass
   `write: true` for INSERT/UPDATE/DELETE. Batches (`;`-separated) are atomic.
4. **On error** — the error JSON carries a `hint`. A "column not found"
   means: re-run `pg_describe_table` and fix the name. Do not guess twice.

## Limits (enforced by the runner, not by you)

- SELECT results: capped at `limit` rows (default 1000, hard max 5000).
  For larger pulls, query in slices (e.g. `WHERE id > <last>` or `OFFSET`)
  and use `out_file` to keep results out of context.
- DML: 1000 affected rows per statement; exceeding rolls back the batch.
- Every cell over 2000 chars is truncated with a marker.
- Statement timeout: 30 s.

## Conventions

- `out_file` under `/ai-platform/workspace/tmp/` for anything over ~50 rows
  or large text cells — keeps the context window clean.
- Audit: every run is appended to `/ai-platform/logs/pg_query_audit.log`.
- The database is `ai_platform`; schema is `public` unless stated otherwise.
- Known tables as of 2026-12-06: `conversations`, `conversation_turns`,
  `user_preferences`, `agent_task_ledger`. Verify with `pg_list_tables` —
  this list goes stale, the catalog does not.
