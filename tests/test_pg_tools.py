#!/usr/bin/env python3
"""test_pg_tools.py — gate/splitter unit tests + live-DB smoke tests.

Unit tests run without a database. Live tests are skipped (not failed)
when postgres-sql-db is unreachable, so the suite is safe anywhere.

Run:  python3 /ai-platform/tests/test_pg_tools.py
"""
import json
import os
import socket
import subprocess
import sys
import tempfile

sys.path.insert(0, "/ai-platform/tools")
sys.path.insert(0, "/ai-platform/utils")

import pg_query  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAIL += 1
        print(f" FAIL {name} {detail}")


# ---------------------------------------------------------------- splitter

def test_splitter():
    print("== splitter ==")
    check("simple split", pg_query.split_statements("SELECT 1; SELECT 2") ==
          ["SELECT 1", "SELECT 2"])
    check("semicolon in string", pg_query.split_statements(
        "SELECT 'a;b' AS x; SELECT 1") == ["SELECT 'a;b' AS x", "SELECT 1"])
    check("semicolon in double-quoted ident", pg_query.split_statements(
        'SELECT "a;b" FROM t; SELECT 1') == ['SELECT "a;b" FROM t', "SELECT 1"])
    check("dollar quote", pg_query.split_statements(
        "SELECT $$a;b$$; SELECT 1") == ["SELECT $$a;b$$", "SELECT 1"])
    check("tagged dollar quote", pg_query.split_statements(
        "SELECT $fn$body;end$fn$; SELECT 1") == ["SELECT $fn$body;end$fn$", "SELECT 1"])
    check("escaped quote", pg_query.split_statements(
        "SELECT 'it''s'; SELECT 1") == ["SELECT 'it''s'", "SELECT 1"])
    check("no trailing semicolon", pg_query.split_statements(
        "SELECT 1; SELECT 2") == ["SELECT 1", "SELECT 2"])
    check("empty input", pg_query.split_statements("   ;;  ") == [])


# --------------------------------------------------------------------- gate

def test_gate():
    print("== gate ==")
    ok = pg_query.gate(["SELECT 1"], write=False)
    check("select allowed", ok == [("select", "SELECT 1")])
    ok = pg_query.gate(["WITH x AS (SELECT 1) SELECT * FROM x"], write=False)
    check("with allowed", ok[0][0] == "select")
    check("values allowed", pg_query.gate(["VALUES (1)"], write=False)[0][0] == "select")

    for stmt in ["DROP TABLE t", "CREATE TABLE t (a int)", "ALTER TABLE t ADD b int",
                "TRUNCATE t", "COPY t FROM STDIN", "GRANT ALL ON t TO u",
                "SET search_path TO x", "DO $$ SELECT 1 $$",
                "VACUUM t", "ANALYZE t", "PREPARE p AS SELECT 1"]:
        try:
            pg_query.gate([stmt], write=False)
            check(f"blocked: {stmt.split()[0]}", False, "was allowed in read mode")
        except ValueError:
            check(f"blocked: {stmt.split()[0]}", True)

    for stmt, want in [("INSERT INTO t VALUES (1)", "dml"),
                       ("UPDATE t SET a = 1", "dml"),
                       ("DELETE FROM t", "dml")]:
        got = pg_query.gate([stmt], write=True)[0][0]
        check(f"write allows {stmt.split()[0]}", got == want)

    for stmt in ["INSERT INTO t VALUES (1)", "UPDATE t SET a = 1", "DELETE FROM t"]:
        try:
            pg_query.gate([stmt], write=False)
            check(f"read blocks {stmt.split()[0]}", False, "allowed in read mode")
        except ValueError:
            check(f"read blocks {stmt.split()[0]}", True)

    try:
        pg_query.gate([], write=False)
        check("empty batch rejected", False)
    except ValueError:
        check("empty batch rejected", True)


# ---------------------------------------------------------------- live DB

def pg_up():
    try:
        socket.create_connection(("postgres-sql-db", 5432), 2).close()
        return True
    except OSError:
        return False


def run_cli(args, timeout=60):
    env = dict(os.environ)
    proc = subprocess.run([sys.executable, "/ai-platform/tools/pg_query.py"] + args,
                          capture_output=True, text=True, timeout=timeout, env=env)
    return proc


def run_schema_cli(args, timeout=60):
    env = dict(os.environ)
    proc = subprocess.run([sys.executable, "/ai-platform/tools/pg_schema.py"] + args,
                          capture_output=True, text=True, timeout=timeout, env=env)
    return proc


def test_live():
    print("== live DB ==")
    if not pg_up():
        print("  skip postgres-sql-db unreachable")
        return
    p = run_schema_cli(["list"])
    d = json.loads(p.stdout)
    check("schema list has tables", d["count"] >= 1 and "tables" in d)
    check("schema list has conversation_turns",
          any(t["table"] == "conversation_turns" for t in d["tables"]))

    p = run_schema_cli(["describe", "conversation_turns"])
    d = json.loads(p.stdout)
    check("describe has columns", len(d["columns"]) >= 5)
    check("describe pk present", d["primary_key"] == ["id"])
    names = {c["name"] for c in d["columns"]}
    check("describe has content col", "content" in names)

    p = run_cli(["run", "SELECT count(*) AS n FROM conversation_turns"])
    d = json.loads(p.stdout)
    check("query returns count", d["total_rows"] == 1 and d["results"][0]["row_count"] == 1)
    check("query count > 0", d["results"][0]["rows"][0][0] > 0)

    p = run_cli(["run", "SELECT id FROM conversation_turns", "--limit", "5"])
    d = json.loads(p.stdout)
    check("limit enforced", d["results"][0]["row_count"] <= 5)

    p = run_cli(["run", "SELECT id FROM conversation_turns", "--limit", "99999"])
    check("hard max limit rejected by argparse", p.returncode == 2)

    p = run_cli(["run", "DROP TABLE conversation_turns"])
    check("DROP gated in read mode", p.returncode == 1 and
          "not allowed" in p.stdout)

    p = run_cli(["run", "SELECT role FROM conversation_turns; "
                       "SELECT source FROM conversations"])
    d = json.loads(p.stdout)
    check("batch runs 2 statements", len(d["results"]) == 2)

    # write path on a throwaway table
    setup = run_cli(["run", "SELECT 1", "--write"])
    check("write mode basic", setup.returncode == 0)


def main():
    test_splitter()
    test_gate()
    test_live()
    print(f"\n{PASS} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
