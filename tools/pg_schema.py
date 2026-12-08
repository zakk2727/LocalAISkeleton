#!/usr/bin/env python3
"""pg_schema.py — read-only schema inspector for the ai_platform database.

Ground-truth catalog queries so agents never guess table/column names.
Every command opens a read-only connection (default_transaction_read_only=on).

Subcommands:
    list [--schema S] [--pattern GLOB]     list tables with size + row estimate
    describe TABLE [--schema S]            columns, types, null, defaults, keys, indexes, comments
    fks [TABLE] [--schema S]               FK join map (this.col -> ref.col)

All output is JSON on stdout. Exit 0 on success, 1 on error (JSON error object).
"""
import argparse
import fnmatch
import json
import sys

sys.path.insert(0, "/ai-platform/utils")
from utils.pg_conn import connect  # noqa: E402


def _fail(msg: str) -> None:
    print(json.dumps({"error": msg}))
    sys.exit(1)


def _fetch(con, sql, params=None):
    with con.cursor() as cur:
        cur.execute(sql, params or ())
        return cur.fetchall()


def cmd_list(args):
    con = connect(readonly=True)
    try:
        rows = _fetch(con, """
            SELECT n.nspname, c.relname,
                   pg_total_relation_size(c.oid::regclass) AS total_bytes,
                   st.n_live_tup::int AS est_rows,
                   to_char(st.last_analyze, 'YYYY-MM-DD HH24:MI:SS') AS last_analyze
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            LEFT JOIN pg_stat_all_tables st
                   ON st.relid = c.oid AND st.schemaname = n.nspname
            WHERE c.relkind = 'r'
              AND n.nspname NOT IN ('pg_catalog', 'information_schema')
            ORDER BY n.nspname, c.relname
        """)
    finally:
        con.close()

    out = []
    for nsp, name, total_bytes, est, last in rows:
        if args.schema and nsp != args.schema:
            continue
        if args.pattern and not fnmatch.fnmatch(name.lower(), args.pattern.lower()):
            continue
        out.append({
            "schema": nsp,
            "table": name,
            "size_bytes": total_bytes,
            "size_human": _human_bytes(total_bytes),
            "est_rows": est,
            "last_analyze": last,
        })
    print(json.dumps({"tables": out, "count": len(out)}, indent=2))


def cmd_describe(args):
    con = connect(readonly=True)
    try:
        # 1) table exists?
        exists = _fetch(con, """
            SELECT n.nspname FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relname = %s AND c.relkind = 'r'
        """, (args.table,))
        if not exists:
            _fail(f"table '{args.table}' not found in ai_platform")
        schema = exists[0][0]

        # 2) columns
        cols = _fetch(con, """
            SELECT a.attname,
                   pg_catalog.format_type(a.atttypid, a.atttypmod),
                   a.attnotnull,
                   pg_get_expr(def.adbin, def.adrelid)
            FROM pg_attribute a
            JOIN pg_class c ON c.oid = a.attrelid
            LEFT JOIN pg_attrdef def ON def.adrelid = c.oid AND def.adnum = a.attnum
            WHERE a.attnum > 0 AND c.relname = %s
            ORDER BY a.attnum
        """, (args.table,))

        # 3) constraints (PK / unique / FK / check)
        cons = _fetch(con, """
            SELECT con.conname, con.contype,
                   ARRAY(
                       SELECT a.attname FROM unnest(con.conkey) WITH ORDINALITY AS k(attnum)
                       JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
                   ),
                   rc.relname AS ref_table,
                   rn.nspname AS ref_schema,
                   ARRAY(
                       SELECT a.attname FROM unnest(con.confkey) WITH ORDINALITY AS k(attnum)
                       JOIN pg_attribute a ON a.attrelid = con.confrelid AND a.attnum = k.attnum
                   )
            FROM pg_constraint con
            JOIN pg_class c ON c.oid = con.conrelid
            LEFT JOIN pg_class rc ON rc.oid = con.confrelid
            LEFT JOIN pg_namespace rn ON rn.oid = rc.relnamespace
            WHERE c.relname = %s
            ORDER BY con.contype, con.conname
        """, (args.table,))

        # 4) indexes
        idx = _fetch(con, """
            SELECT i.relname, am.amname, ix.indisunique, ix.indisprimary,
                   ARRAY(SELECT a.attname FROM unnest(ix.indkey) WITH ORDINALITY AS k(attnum)
                         JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum)
            FROM pg_index ix
            JOIN pg_class c ON c.oid = ix.indrelid
            JOIN pg_class i ON i.oid = ix.indexrelid
            JOIN pg_am am ON am.oid = i.relam
            WHERE c.relname = %s
            ORDER BY i.relname
        """, (args.table,))

        # 5) comments (table + per-column)
        tcomment = _fetch(con, """
            SELECT obj_description(c.oid, 'pg_class')
            FROM pg_class c WHERE c.relname = %s
        """, (args.table,))
        cc = _fetch(con, """
            SELECT a.attname, col_description(c.oid, a.attnum)
            FROM pg_attribute a
            JOIN pg_class c ON c.oid = a.attrelid
            WHERE a.attnum > 0 AND c.relname = %s
        """, (args.table,))
        col_comments = {name: desc for name, desc in cc}
    finally:
        con.close()

    col_rows = []
    for name, typ, notnull, default in cols:
        col_rows.append({
            "name": name,
            "type": typ,
            "not_null": bool(notnull),
            "default": default,
            "comment": col_comments.get(name),
        })

    pk_cols = []
    fk_list = []
    unique_list = []
    check_list = []
    for name, ctype, cols_arr, ref_table, ref_schema, conf_arr in cons:
        if ctype == 'p':
            pk_cols = list(cols_arr)
        elif ctype == 'u':
            unique_list.append({"name": name, "columns": list(cols_arr)})
        elif ctype == 'f':
            fk_list.append({
                "name": name,
                "columns": list(cols_arr),
                "references": f"{ref_schema}.{ref_table}" if ref_table else None,
                "reference_columns": list(conf_arr) if conf_arr else [],
            })
        elif ctype == 'c':
            check_list.append(name)

    index_list = []
    for iname, amname, iunique, ipk, icols in idx:
        index_list.append({
            "name": iname,
            "type": amname,
            "unique": iunique,
            "primary": ipk,
            "columns": list(icols),
        })

    print(json.dumps({
        "table": args.table,
        "schema": schema,
        "comment": tcomment[0][0] if tcomment else None,
        "primary_key": pk_cols,
        "columns": col_rows,
        "foreign_keys": fk_list,
        "unique_constraints": unique_list,
        "check_constraints": check_list,
        "indexes": index_list,
    }, indent=2))


def cmd_fks(args):
    con = connect(readonly=True)
    try:
        if args.table:
            rows = _fetch(con, """
                SELECT n.nspname, c.relname,
                       ARRAY(SELECT a.attname FROM unnest(con.conkey) WITH ORDINALITY AS k(attnum)
                             JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum),
                       rn.nspname || '.' || rc.relname,
                       ARRAY(SELECT a.attname FROM unnest(con.confkey) WITH ORDINALITY AS k(attnum)
                             JOIN pg_attribute a ON a.attrelid = con.confrelid AND a.attnum = k.attnum)
                FROM pg_constraint con
                JOIN pg_class c ON c.oid = con.conrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                JOIN pg_class rc ON rc.oid = con.confrelid
                JOIN pg_namespace rn ON rn.oid = rc.relnamespace
                WHERE con.contype = 'f' AND c.relname = %s
                ORDER BY n.nspname, c.relname
            """, (args.table,))
        else:
            rows = _fetch(con, """
                SELECT n.nspname, c.relname,
                       ARRAY(SELECT a.attname FROM unnest(con.conkey) WITH ORDINALITY AS k(attnum)
                             JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum),
                       rn.nspname || '.' || rc.relname,
                       ARRAY(SELECT a.attname FROM unnest(con.confkey) WITH ORDINALITY AS k(attnum)
                             JOIN pg_attribute a ON a.attrelid = con.confrelid AND a.attnum = k.attnum)
                FROM pg_constraint con
                JOIN pg_class c ON c.oid = con.conrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                JOIN pg_class rc ON rc.oid = con.confrelid
                JOIN pg_namespace rn ON rn.oid = rc.relnamespace
                WHERE con.contype = 'f'
                ORDER BY n.nspname, c.relname
            """)
    finally:
        con.close()

    out = []
    for nsp, table, cols, ref, refcols in rows:
        out.append({
            "schema": nsp,
            "table": table,
            "columns": list(cols),
            "references": ref,
            "reference_columns": list(refcols),
        })
    print(json.dumps({"foreign_keys": out, "count": len(out)}, indent=2))


def _human_bytes(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return f"{n:.1f} PB"


def main():
    p = argparse.ArgumentParser(prog="pg_schema.py")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="list tables")
    p_list.add_argument("--schema", default="public")
    p_list.add_argument("--pattern", default=None, help="glob filter on table name")

    p_desc = sub.add_parser("describe", help="describe a table")
    p_desc.add_argument("table")
    p_desc.add_argument("--schema", default="public")

    p_fks = sub.add_parser("fks", help="FK join map")
    p_fks.add_argument("table", nargs="?")
    p_fks.add_argument("--schema", default="public")

    args = p.parse_args()
    {"list": cmd_list, "describe": cmd_describe, "fks": cmd_fks}[args.cmd](args)


if __name__ == "__main__":
    main()
