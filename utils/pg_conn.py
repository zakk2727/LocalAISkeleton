"""pg_conn.py — shared Postgres connection helper for /ai-platform tools.

Env config (same convention as memory_store.py / conversation_ingest.py):
    PG_HOST (default postgres-sql-db)
    PG_PORT (default 5432)
    PG_DB   (default ai_platform)
    PG_USER (default platform_dev)
    PG_PASS (default secure_dev_password)
    PG_CONNECT_TIMEOUT (seconds, default 5)
    PG_STATEMENT_TIMEOUT_MS (default 30000)

Read-only is enforced at the server level via default_transaction_read_only
so that even a buggy caller cannot write through a "read" connection.
"""
import os

import psycopg2

PG_HOST = os.environ.get("PG_HOST", "postgres-sql-db")
PG_PORT = int(os.environ.get("PG_PORT", "5432"))
PG_DB = os.environ.get("PG_DB", "ai_platform")
PG_USER = os.environ.get("PG_USER", "platform_dev")
PG_PASS = os.environ.get("PG_PASS", "secure_dev_password")
PG_CONNECT_TIMEOUT = int(os.environ.get("PG_CONNECT_TIMEOUT", "5"))
PG_STATEMENT_TIMEOUT_MS = int(os.environ.get("PG_STATEMENT_TIMEOUT_MS", "30000"))


def connect(readonly: bool = True,
            statement_timeout_ms: int = PG_STATEMENT_TIMEOUT_MS) -> "psycopg2.extensions.connection":
    """Open a connection with a hard statement timeout.

    readonly=True sets default_transaction_read_only=on (server-side, so no
    statement in this connection can mutate data).
    """
    ro = "on" if readonly else "off"
    con = psycopg2.connect(
        host=PG_HOST,
        port=PG_PORT,
        dbname=PG_DB,
        user=PG_USER,
        password=PG_PASS,
        connect_timeout=PG_CONNECT_TIMEOUT,
        options=f"-c default_transaction_read_only={ro}",
    )
    # Belt: session-level read-only flag as well (covers autocommit edge cases).
    con.set_session(readonly=readonly)
    with con.cursor() as cur:
        cur.execute("SET SESSION statement_timeout = %s", (int(statement_timeout_ms),))
    con.commit()
    return con


def dsn() -> str:
    """Human-readable DSN (password included — for logs/errors only)."""
    return f"postgresql://{PG_USER}:***@{PG_HOST}:{PG_PORT}/{PG_DB}"
