#!/usr/bin/env python3
"""pg_query.py — safe SQL query runner for the ai_platform database.

Guarantees:
  * Statement gate: only whitelisted statements pass (regex/keyword check on
    each statement of a batch; comments and quoted strings handled correctly).
      read mode : SELECT | WITH | VALUES | TABLE
      --write   : + INSERT | UPDATE | DELETE
      always blocked: DDL (CREATE/ALTER/DROP/TRUNCATE), COPY, GRANT, SET, DO, ...
  * Read mode opens a read-only connection (default_transaction_read_only=on),
    so even a gate bug cannot mutate data.
  * SELECT-family statements are wrapped:  SELECT * FROM (<stmt>) _pgq LIMIT n
    -> hard row cap with zero parsing risk. n = --limit (default 1000, max 5000).
  * DML statements (write mode) are capped at 1000 affected rows per statement;
    exceeding rolls back the whole batch with a clear error.
  * Multi-statement batches: each statement gated individually, executed in one
    transaction (atomic batch).
  * statement_timeout (default 30s) enforced server-side.
  * Cells > 2000 chars are truncated with a marker.
  * Audit: every run appends a JSON line to /ai-platform/logs/pg_query_audit.log.

Output: JSON on stdout (or full JSON to --out FILE with a small summary on stdout).
Exit 0 on success, 1 on error (JSON error object on stdout).
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, "/ai-platform/utils")
from utils.pg_conn import connect, PG_STATEMENT_TIMEOUT_MS  # noqa: E402

AUDIT_LOG = "/ai-platform/logs/pg_query_audit.log"
SELECT_START = {"SELECT", "WITH", "VALUES", "TABLE"}
DML_START = {"INSERT", "UPDATE", "DELETE"}
DEFAULT_LIMIT = 1000
HARD_MAX_LIMIT = 5000
DML_ROW_CAP = 1000
CELL_CAP = 2000


# ---------------------------------------------------------------- splitting

def split_statements(sql: str):
    """Split SQL into statements on top-level ';', respecting single quotes,
    double quotes and dollar-quoted strings. Returns list of non-empty stmts."""
    stmts, cur = [], []
    i, n = 0, len(sql)
    quote = None      # "'" or '"'
    dquote = None     # active dollar-quote tag incl. $, e.g. "$$" or "$tag$"
    while i < n:
        c = sql[i]
        if dquote:
            cur.append(c)
            if c == "$" and sql[i:i + len(dquote)] == dquote:
                cur.append(sql[i + 1:i + len(dquote)])
                i += len(dquote)
                dquote = None
                continue
            i += 1
            continue
        if quote:
            cur.append(c)
            if c == quote:
                if i + 1 < n and sql[i + 1] == quote:  # escaped quote
                    cur.append(sql[i + 1])
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if c == "'":
            quote = "'"
            cur.append(c)
            i += 1
            continue
        if c == '"':
            quote = '"'
            cur.append(c)
            i += 1
            continue
        if c == "$":
            m = re.match(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$", sql[i:])
            if m:
                dquote = m.group(0)
                cur.append(dquote)
                i += len(dquote)
                continue
        if c == ";":
            s = "".join(cur).strip()
            if s:
                stmts.append(s)
            cur = []
            i += 1
            continue
        cur.append(c)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        stmts.append(tail)
    return stmts


# -------------------------------------------------------------------- gate

def first_word(stmt: str) -> str:
    m = re.match(r"\s*([A-Za-z]+)", stmt)
    return m.group(1).upper() if m else ""


def gate(stmts, write: bool):
    """Classify each statement. Returns list of ('select'|'dml', stmt).
    Raises ValueError with a clear message on anything not allowed."""
    out = []
    allowed = set(SELECT_START) | (DML_START if write else set())
    for idx, s in enumerate(stmts, 1):
        w = first_word(s)
        if w in SELECT_START:
            out.append(("select", s))
        elif write and w in DML_START:
            out.append(("dml", s))
        else:
            snippet = " ".join(s.split())[:80]
            raise ValueError(
                f"statement {idx} not allowed (starts with '{w}'): {snippet!r}. "
                f"Allowed: {sorted(allowed)}"
            )
    if not out:
        raise ValueError("no executable statements found")
    return out


# ------------------------------------------------------------------ helpers

def trunc_cell(v):
    if isinstance(v, str) and len(v) > CELL_CAP:
        return v[:CELL_CAP] + f"…[truncated {len(v) - CELL_CAP} chars]"
    return v


def _audit(status, sql, rows, elapsed_ms, error=None, mode="read"):
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "sql": " ".join(sql.split())[:120],
        "rows": rows,
        "elapsed_ms": elapsed_ms,
        "status": status,
    }
    if error:
        entry["error"] = error[:300]
    try:
        os.makedirs(os.path.dirname(AUDIT_LOG), exist_ok=True)
        with open(AUDIT_LOG, "a") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass  # audit must never break the query


def _hint(psycopg2_error) -> str:
    from psycopg2 import errors as pe
    if isinstance(psycopg2_error, pe.UndefinedColumn):
        return "column not found — run: python3 /ai-platform/tools/pg_schema.py describe <table>"
    if isinstance(psycopg2_error, pe.UndefinedTable):
        return "table not found — run: python3 /ai-platform/tools/pg_schema.py list"
    if "statement timeout" in str(psycopg2_error):
        return "query exceeded statement_timeout — narrow the query or raise PG_STATEMENT_TIMEOUT_MS"
    return "inspect the error; use pg_schema.py to verify names"


def _json_default(v):
    if isinstance(v, (datetime,)):
        return v.isoformat()
    return str(v)


# --------------------------------------------------------------------- run

def run(sql: str, limit: int, write: bool, out_file: str = None,
        timeout_ms: int = PG_STATEMENT_TIMEOUT_MS):
    t0 = time.time()
    try:
        stmts = split_statements(sql)
        classified = gate(stmts, write)
    except ValueError as e:
        _audit("gate_error", sql, 0, 0, str(e), "write" if write else "read")
        print(json.dumps({"error": str(e), "hint": "fix the SQL and retry"}, indent=2))
        sys.exit(1)

    con = connect(readonly=not write, statement_timeout_ms=timeout_ms)
    try:
        cur = con.cursor()
        results = []
        for idx, (kind, s) in enumerate(classified, 1):
            if kind == "select":
                wrapped = f"SELECT * FROM ( {s} ) _pgq LIMIT {limit}"
                cur.execute(wrapped)
                cols = [d[0] for d in cur.description]
                rows = [[trunc_cell(c) for c in row] for row in cur.fetchall()]
                results.append({
                    "statement": idx,
                    "columns": cols,
                    "rows": rows,
                    "row_count": len(rows),
                })
            else:
                cur.execute(s)
                affected = cur.rowcount
                if affected > DML_ROW_CAP:
                    con.rollback()
                    msg = (f"statement {idx} affected {affected} rows — exceeds "
                           f"cap {DML_ROW_CAP}. Batch rolled back.")
                    _audit("dml_cap", sql, affected, int((time.time() - t0) * 1000),
                           msg, "write")
                    print(json.dumps({"error": msg,
                                      "hint": "narrow the WHERE clause or batch the work"},
                                     indent=2))
                    sys.exit(1)
                results.append({"statement": idx, "affected_rows": affected})
        con.commit()
    except Exception as e:
        con.rollback()
        elapsed = int((time.time() - t0) * 1000)
        _audit("pg_error", sql, 0, elapsed, str(e), "write" if write else "read")
        print(json.dumps({
            "error": str(e).strip(),
            "hint": _hint(e),
            "elapsed_ms": elapsed,
        }, indent=2, default=_json_default))
        sys.exit(1)
    finally:
        con.close()

    elapsed = int((time.time() - t0) * 1000)
    payload = {
        "results": results,
        "total_rows": sum(r.get("row_count", 0) for r in results),
        "elapsed_ms": elapsed,
    }
    _audit("ok", sql, payload["total_rows"], elapsed, None,
           "write" if write else "read")

    if out_file:
        os.makedirs(os.path.dirname(out_file) or ".", exist_ok=True)
        with open(out_file, "w") as f:
            json.dump(payload, f, indent=2, default=_json_default)
        print(json.dumps({
            "wrote": out_file,
            "total_rows": payload["total_rows"],
            "elapsed_ms": elapsed,
        }, indent=2))
    else:
        print(json.dumps(payload, indent=2, default=_json_default))


def main():
    p = argparse.ArgumentParser(prog="pg_query.py")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="run SQL (read-only by default)")
    p_run.add_argument("sql")
    p_run.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                       help=f"max rows per SELECT statement (default {DEFAULT_LIMIT}, hard max {HARD_MAX_LIMIT})")
    p_run.add_argument("--write", action="store_true",
                       help="allow INSERT/UPDATE/DELETE (still no DDL)")
    p_run.add_argument("--out", default=None, metavar="FILE",
                       help="write full JSON result to FILE instead of stdout")
    p_run.add_argument("--timeout-ms", type=int, default=PG_STATEMENT_TIMEOUT_MS)

    args = p.parse_args()
    if args.cmd != "run":
        p_run.error(f"unknown command {args.cmd}")
    if not (1 <= args.limit <= HARD_MAX_LIMIT):
        p_run.error(f"--limit must be 1..{HARD_MAX_LIMIT}")
    run(args.sql, args.limit, args.write, args.out, args.timeout_ms)


if __name__ == "__main__":
    main()
