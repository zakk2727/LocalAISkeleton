"""cron_store.py — PG-backed cron job registry (data layer).

Tables (ai_platform, schema public):
    cron_jobs      — job definitions (name UNIQUE, 5-field cron schedule)
    cron_job_runs  — per-run audit (status, exit_code, output tails)

Timezone contract:
    Schedules are 5-field cron expressions authored in America/Chicago
    (CST/CDT; zoneinfo handles DST). next_run_at / last_run_at are stored
    as TIMESTAMPTZ (UTC internally). next_run_cst() is the single place
    where CST interpretation happens, so job creation is unambiguous.

Env: psycopg2 must be importable (production: system python; verification
host: PYTHONPATH=/ai-platform/workspace/tmp/pgenv). Connects via
utils/pg_conn.py (creds from /ai-platform/.env, server-side statement
timeout, read-only flag when readonly=True).

Public API (timestamps out as ISO strings; in as tz-aware datetime):
    ensure_schema()                                        -> None
    create_job(name, schedule, command, container=None,
               working_dir=None, env=None, timeout_seconds=300,
               notes=None, next_run_at=None)               -> dict
    get_job(name)                                          -> dict | None
    list_jobs(include_disabled=True)                        -> list[dict]
    set_enabled(name, enabled)                              -> bool
    delete_job(name)                                       -> bool
    claim_job(job_id, expected_next_run_at, next_run_at)    -> bool
    record_run(job_id, status, exit_code=None,
               stdout_tail=None, stderr_tail=None,
               duration_ms=None)                            -> int
    update_next(name, next_run_at, last_run_at=None)        -> bool
    next_run_cst(schedule, start=None)                      -> datetime (UTC)
"""
import json
import re
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, "/ai-platform/utils")
from pg_conn import connect  # noqa: E402

import psycopg2  # noqa: E402
from psycopg2.extras import Json  # noqa: E402
from croniter import croniter  # noqa: E402  (vendored at /ai-platform/utils/croniter)

CST = ZoneInfo("America/Chicago")

JOB_COLUMNS = (
    "id, name, schedule, command, enabled, container, working_dir, env, "
    "timeout_seconds, next_run_at, last_run_at, last_status, run_count, "
    "fail_count, notes, created_at, updated_at"
)

_DDL = (
    """
    CREATE TABLE IF NOT EXISTS cron_jobs (
        id              BIGSERIAL PRIMARY KEY,
        name            TEXT NOT NULL UNIQUE,
        schedule        TEXT NOT NULL,
        command         TEXT NOT NULL,
        enabled         BOOLEAN NOT NULL DEFAULT TRUE,
        container       TEXT,
        working_dir     TEXT,
        env             JSONB NOT NULL DEFAULT '{}'::jsonb,
        timeout_seconds INTEGER NOT NULL DEFAULT 300,
        next_run_at     TIMESTAMPTZ,
        last_run_at     TIMESTAMPTZ,
        last_status     TEXT,
        run_count       INTEGER NOT NULL DEFAULT 0,
        fail_count      INTEGER NOT NULL DEFAULT 0,
        notes           TEXT,
        created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cron_job_runs (
        id           BIGSERIAL PRIMARY KEY,
        job_id     INTEGER NOT NULL REFERENCES cron_jobs(id),
        started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        finished_at TIMESTAMPTZ,
        status     TEXT NOT NULL DEFAULT 'running'
                   CHECK (status IN ('running','success','failure','timeout')),
        exit_code  INTEGER,
        stdout_tail TEXT,
        stderr_tail TEXT,
        duration_ms INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_cron_job_runs_job "
    "ON cron_job_runs (job_id, started_at DESC)",
)

# Fast structural pre-filter for a single cron field (digits, names, *, /,
# -, commas). croniter is the final authority on semantics.
_FIELD_OK = re.compile(r"^[0-9A-Za-z*/,-]+$")


def _iso(dt):
    return dt.astimezone(timezone.utc).isoformat() if dt else None


def _job_to_dict(row):
    cols = ("id", "name", "schedule", "command", "enabled", "container",
            "working_dir", "env", "timeout_seconds", "next_run_at",
            "last_run_at", "last_status", "run_count", "fail_count",
            "notes", "created_at", "updated_at")
    d = dict(zip(cols, row))
    for k in ("next_run_at", "last_run_at", "created_at", "updated_at"):
        d[k] = _iso(d[k])
    return d


def _wrap(fn):
    """Translate psycopg2 errors into clean RuntimeErrors (no raw tracebacks)."""
    def inner(*a, **kw):
        try:
            return fn(*a, **kw)
        except psycopg2.Error as e:
            first = str(e).strip().splitlines()[0] if str(e).strip() else e.__class__.__name__
            raise RuntimeError(f"cron_store: {first}") from None
    return inner


# ---------------------------------------------------------------- schema

@_wrap
def ensure_schema() -> None:
    con = connect(readonly=False)
    try:
        for stmt in _DDL:
            with con.cursor() as cur:
                cur.execute(stmt)
        con.commit()
    finally:
        con.close()


# ---------------------------------------------------------------- jobs

@_wrap
def create_job(name, schedule, command, container=None, working_dir=None,
               env=None, timeout_seconds=300, notes=None, next_run_at=None):
    env = env or {}
    # Validate the schedule up front (raises ValueError on bad input).
    next_run_cst(schedule)
    if next_run_at is None:
        next_run_at = next_run_cst(schedule)
    pre_exists = get_job(name) is not None
    con = connect(readonly=False)
    try:
        with con.cursor() as cur:
            cur.execute(
                """
                INSERT INTO cron_jobs
                    (name, schedule, command, container, working_dir, env,
                     timeout_seconds, notes, next_run_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (name) DO UPDATE SET
                    schedule        = EXCLUDED.schedule,
                    command         = EXCLUDED.command,
                    container       = EXCLUDED.container,
                    working_dir     = EXCLUDED.working_dir,
                    env             = EXCLUDED.env,
                    timeout_seconds = EXCLUDED.timeout_seconds,
                    notes           = EXCLUDED.notes,
                    next_run_at     = EXCLUDED.next_run_at,
                    updated_at      = now()
                RETURNING id
                """,
                (name, schedule, command, container, working_dir,
                 Json(env), int(timeout_seconds), notes, next_run_at),
            )
            job_id = cur.fetchone()[0]
        con.commit()
        with con.cursor() as cur:
            cur.execute(f"SELECT {JOB_COLUMNS} FROM cron_jobs WHERE id = %s",
                        (job_id,))
            row = cur.fetchone()
        return {"action": "updated" if pre_exists else "created",
                "job": _job_to_dict(row)}
    finally:
        con.close()


@_wrap
def get_job(name):
    con = connect(readonly=True)
    try:
        with con.cursor() as cur:
            cur.execute(f"SELECT {JOB_COLUMNS} FROM cron_jobs WHERE name = %s",
                        (name,))
            row = cur.fetchone()
        return _job_to_dict(row) if row else None
    finally:
        con.close()


@_wrap
def list_jobs(include_disabled=True):
    con = connect(readonly=True)
    try:
        sql = f"SELECT {JOB_COLUMNS} FROM cron_jobs"
        if not include_disabled:
            sql += " WHERE enabled"
        sql += " ORDER BY name"
        with con.cursor() as cur:
            cur.execute(sql)
            return [_job_to_dict(r) for r in cur.fetchall()]
    finally:
        con.close()


@_wrap
def set_enabled(name, enabled):
    con = connect(readonly=False)
    try:
        with con.cursor() as cur:
            cur.execute(
                "UPDATE cron_jobs SET enabled = %s, updated_at = now() "
                "WHERE name = %s", (bool(enabled), name))
            found = cur.rowcount > 0
        con.commit()
        return found
    finally:
        con.close()


@_wrap
def delete_job(name):
    con = connect(readonly=False)
    try:
        with con.cursor() as cur:
            cur.execute(
                "DELETE FROM cron_job_runs WHERE job_id = "
                "(SELECT id FROM cron_jobs WHERE name = %s)", (name,))
            cur.execute("DELETE FROM cron_jobs WHERE name = %s", (name,))
            found = cur.rowcount > 0
        con.commit()
        return found
    finally:
        con.close()


# ---------------------------------------------------------------- runs

@_wrap
def claim_job(job_id, expected_next_run_at, next_run_at):
    """Race-safe atomic claim: succeeds only if next_run_at still equals
    expected_next_run_at (i.e. no other daemon/claim moved it first)."""
    con = connect(readonly=False)
    try:
        with con.cursor() as cur:
            cur.execute(
                "UPDATE cron_jobs SET last_run_at = now(), next_run_at = %s, "
                "updated_at = now() WHERE id = %s AND next_run_at = %s "
                "RETURNING id",
                (next_run_at, job_id, expected_next_run_at))
            claimed = cur.fetchone() is not None
        con.commit()
        return claimed
    finally:
        con.close()


@_wrap
def record_run(job_id, status, exit_code=None, stdout_tail=None,
               stderr_tail=None, duration_ms=None):
    assert status in ("success", "failure", "timeout")
    con = connect(readonly=False)
    try:
        with con.cursor() as cur:
            cur.execute(
                """
                INSERT INTO cron_job_runs
                    (job_id, status, exit_code, stdout_tail, stderr_tail,
                     duration_ms, finished_at)
                VALUES (%s, %s, %s, %s, %s, %s, now())
                RETURNING id
                """,
                (job_id, status, exit_code, stdout_tail, stderr_tail,
                 duration_ms))
            run_id = cur.fetchone()[0]
            cur.execute(
                """
                UPDATE cron_jobs
                   SET run_count  = run_count + 1,
                       fail_count = fail_count + %s,
                       last_status = %s,
                       updated_at = now()
                 WHERE id = %s
                """,
                (0 if status == "success" else 1, status, job_id))
        con.commit()
        return run_id
    finally:
        con.close()


@_wrap
def update_next(name, next_run_at, last_run_at=None):
    con = connect(readonly=False)
    try:
        with con.cursor() as cur:
            if last_run_at is None:
                cur.execute(
                    "UPDATE cron_jobs SET next_run_at = %s, updated_at = now() "
                    "WHERE name = %s", (next_run_at, name))
            else:
                cur.execute(
                    "UPDATE cron_jobs SET next_run_at = %s, last_run_at = %s, "
                    "updated_at = now() WHERE name = %s",
                    (next_run_at, last_run_at, name))
            found = cur.rowcount > 0
        con.commit()
        return found
    finally:
        con.close()


# ---------------------------------------------------------------- schedule

def next_run_cst(schedule, start=None):
    """Validate a 5-field cron schedule and return the NEXT fire time as a
    tz-aware UTC datetime. The expression is interpreted in America/Chicago
    (CST/CDT; DST handled by zoneinfo).

    Raises ValueError for malformed schedules.
    """
    fields = schedule.split()
    if len(fields) != 5:
        raise ValueError(
            f"schedule must be a 5-field cron expression "
            f"'MIN HOUR DOM MON DOW' (got {len(fields)} field(s): {schedule!r})")
    for f in fields:
        if not _FIELD_OK.match(f):
            raise ValueError(
                f"invalid cron field {f!r} in schedule {schedule!r}")
    if start is None:
        start = datetime.now(timezone.utc)
    local = start.astimezone(CST) if start.tzinfo else start.replace(tzinfo=CST)
    try:
        nxt = croniter(schedule, local).get_next(datetime)
    except Exception as e:
        raise ValueError(f"invalid cron schedule {schedule!r}: {e}") from None
    if nxt.tzinfo is None:
        nxt = nxt.replace(tzinfo=CST)
    return nxt.astimezone(timezone.utc)


if __name__ == "__main__":
    ensure_schema()
    res = create_job("cron_store_selftest", "*/5 * * * *", "echo selftest")
    job = res["job"]
    assert job["name"] == "cron_store_selftest"
    assert job["next_run_at"] is not None
    claimed = claim_job(job["id"],
                        datetime.fromisoformat(job["next_run_at"]),
                        next_run_cst("*/5 * * * *"))
    assert claimed, "claim_job failed to claim the selftest job"
    record_run(job["id"], "success", exit_code=0)
    listed = list_jobs()
    selftest = [j for j in listed if j["name"] == "cron_store_selftest"]
    assert selftest and selftest[0]["run_count"] == 1
    assert delete_job("cron_store_selftest") is True
    assert get_job("cron_store_selftest") is None
    print("CRON_STORE_SELFTEST_OK")
