#!/usr/bin/env python3
"""test_cron_tool.py — cron registry unit tests + live-DB smoke tests.

Unit tests (schedule validation, env parsing) run without a database.
Live tests are skipped (not failed) when postgres-sql-db is unreachable,
so the suite is safe anywhere.

Run:  python3 /ai-platform/tests/test_cron_tool.py
"""
import json
import socket
import subprocess
import sys

sys.path.insert(0, "/ai-platform/utils")

PASS = 0
FAIL = 0
CLI = "/ai-platform/tools/cron_tool.py"
ENV = {"PYTHONPATH": "/ai-platform/workspace/tmp/pgenv:/ai-platform/utils"}


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok  {name}")
    else:
        FAIL += 1
        print(f" FAIL {name} {detail}")


def cli(*args):
    proc = subprocess.run(
        ["python3", CLI, *args], capture_output=True, text=True,
        timeout=120, env=ENV)
    try:
        out = json.loads(proc.stdout)
    except Exception:
        out = {"_raw": proc.stdout}
    return proc.returncode, out


# ---------------------------------------------------------------- unit

def test_schedule_validation():
    print("== schedule validation (unit) ==")
    from cron_store import next_run_cst
    ok = ["*/5 * * * *", "0 9 * * *", "0 0 1 JAN *", "15 10 * * MON-FRI"]
    for s in ok:
        try:
            next_run_cst(s)
            check(f"accepts {s!r}", True)
        except ValueError as e:
            check(f"accepts {s!r}", False, str(e))
    bad = ["61 * * * *", "* * * *", "a b c d e", "*/0 * * * *"]
    for s in bad:
        try:
            next_run_cst(s)
            check(f"rejects {s!r}", False, "no exception raised")
        except ValueError:
            check(f"rejects {s!r}", True)


def test_cst_interpretation():
    print("== CST interpretation (unit) ==")
    from datetime import datetime, timezone
    from cron_store import next_run_cst
    # 9:00 CST = 14:00/15:00 UTC depending on DST; Dec 8 is CST (-06:00)
    start = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)  # 06:00 CST
    nxt = next_run_cst("0 9 * * *", start)
    check("daily 9:00 CST -> 15:00 UTC (winter)",
          nxt.astimezone(timezone.utc).hour == 15 and
          nxt.astimezone(timezone.utc).minute == 0,
          nxt.isoformat())
    # Same wall-clock in summer (CDT, -05:00): 9:00 CDT = 14:00 UTC
    start_s = datetime(2026, 7, 8, 12, 0, 0, tzinfo=timezone.utc)  # 07:00 CDT
    nxt_s = next_run_cst("0 9 * * *", start_s)
    check("daily 9:00 CDT -> 14:00 UTC (summer, DST handled)",
          nxt_s.astimezone(timezone.utc).hour == 14, nxt_s.isoformat())


# ---------------------------------------------------------------- live

def _db_reachable():
    try:
        socket.create_connection(("postgres-sql-db", 5432), timeout=3)
        return True
    except OSError:
        return False


def test_live():
    print("== live DB smoke ==")
    if not _db_reachable():
        print("  skip postgres-sql-db unreachable")
        return
    name = "cron_tool_test"
    rc, out = cli("create", name, "--schedule", "*/5 * * * *",
                  "--command", "echo cron-test", "--env", "A=1",
                  "--notes", "test")
    check("create", rc == 0 and out.get("action") in ("created", "updated"),
          json.dumps(out)[:300])
    check("created has next_run_at",
          (out.get("job") or {}).get("next_run_at") is not None)

    rc, out = cli("create", name, "--schedule", "0 * * * *",
                  "--command", "echo cron-test-2")
    check("upsert -> updated", rc == 0 and out.get("action") == "updated",
          json.dumps(out)[:300])

    rc, out = cli("run", name)
    check("manual run success", rc == 0 and out.get("status") == "success"
          and "cron-test-2" in (out.get("stdout_tail") or ""),
          json.dumps(out)[:300])

    rc, out = cli("disable", name)
    check("disable", rc == 0 and out.get("enabled") is False)
    rc, out = cli("enable", name)
    check("enable", rc == 0 and out.get("enabled") is True)

    rc, out = cli("list", "--all")
    check("list contains test job",
          rc == 0 and any(j["name"] == name for j in out.get("jobs", [])))

    rc, out = cli("status")
    check("status returns daemon block", rc == 0 and "daemon" in out)

    rc, out = cli("remove", name)
    check("remove", rc == 0 and out.get("removed") == name)
    rc, out = cli("run", name)
    check("run after remove -> error", rc != 0 and "not found" in
          json.dumps(out))

    # failure path: non-zero exit recorded as failure
    cli("create", name, "--schedule", "*/5 * * * *",
        "--command", "exit 3")
    rc, out = cli("run", name)
    check("nonzero exit -> failure status",
          rc == 0 and out.get("status") == "failure"
          and out.get("exit_code") == 3, json.dumps(out)[:300])
    cli("remove", name)


def main():
    test_schedule_validation()
    test_cst_interpretation()
    test_live()
    print(f"\n{PASS} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
