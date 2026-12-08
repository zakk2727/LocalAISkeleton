#!/usr/bin/env python3
"""cron_tool.py — automated cron jobs backed by the ai_platform database.

Job definitions live in PG (cron_jobs) and every execution is audited in
cron_job_runs, so the registry survives container restarts. A detached
daemon (tools/cron_tool.py daemon) polls the table and fires due jobs.

Timezone: schedules are 5-field cron expressions authored in America/Chicago
(CST/CDT; DST handled). next_run_at is stored as TIMESTAMPTZ (UTC) and the
CST display is shown at creation time.

Subcommands:
    create NAME --schedule S --command CMD [--container C] [--dir D]
               [--env K=V]... [--timeout S] [--notes ...]
    list [--all]
    update NAME [--schedule S] [--command CMD] [--container C] [--dir D]
               [--env K=V]... [--timeout S] [--notes ...] [--enable|--disable]
    enable NAME
    disable NAME
    remove NAME
    run NAME              # trigger immediately (recorded in cron_job_runs)
    status                # daemon liveness + per-job summary
    daemon [--interval 15]

Output: JSON on stdout. Exit 0 on success, 1 on error.
"""
import argparse
import json
import os
import signal
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, "/ai-platform/utils")
from cron_store import (  # noqa: E402
    ensure_schema, create_job, get_job, list_jobs, set_enabled, delete_job,
    claim_job, record_run, update_next, next_run_cst, CST,
)

PID_FILE = "/ai-platform/workspace/cron_scheduler.pid"
LOG_FILE = "/ai-platform/logs/cron_scheduler.log"
TAIL_BYTES = 4096


def _fail(msg):
    print(json.dumps({"error": msg}))
    sys.exit(1)


def _ok(payload):
    print(json.dumps(payload, indent=2))
    sys.exit(0)


def _cst_display(iso_str):
    if not iso_str:
        return None
    dt = datetime.fromisoformat(iso_str)
    return dt.astimezone(CST).strftime("%Y-%m-%d %H:%M %Z")


def _parse_env(pairs):
    env = {}
    for p in pairs or []:
        if "=" not in p:
            _fail(f"--env expects K=V, got {p!r}")
        k, v = p.split("=", 1)
        env[k] = v
    return env


def _job_view(job):
    d = dict(job)
    d["next_run_cst"] = _cst_display(d.get("next_run_at"))
    d["last_run_cst"] = _cst_display(d.get("last_run_at"))
    return d


# ---------------------------------------------------------------- exec

def _run_command(job):
    """Execute a job's command; returns (status, exit_code, out, err, ms)."""
    import subprocess
    env = dict(os.environ)
    env.update(job.get("env") or {})
    started = time.monotonic()
    try:
        proc = subprocess.run(
            ["/bin/bash", "-c", job["command"]],
            capture_output=True, text=True,
            timeout=job["timeout_seconds"],
            cwd=job.get("working_dir") or None,
            env=env,
        )
        status = "success" if proc.returncode == 0 else "failure"
        code = proc.returncode
        out, err = proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as e:
        status, code = "timeout", None
        out = e.stdout if isinstance(e.stdout, str) else ""
        err = e.stderr if isinstance(e.stderr, str) else ""
    except Exception as e:
        status, code = "failure", None
        out, err = "", str(e)
    return status, code, out, err, int((time.monotonic() - started) * 1000)


def _tail(s):
    s = s or ""
    return s[-TAIL_BYTES:] if len(s) > TAIL_BYTES else s


def _trigger(name):
    job = get_job(name)
    if job is None:
        _fail(f"job {name!r} not found")
    status, code, out, err, ms = _run_command(job)
    record_run(job["id"], status, exit_code=code,
               stdout_tail=_tail(out), stderr_tail=_tail(err), duration_ms=ms)
    # Keep the schedule consistent: advance next_run_at past now so the
    # daemon does not double-fire on top of the manual trigger.
    if job["enabled"]:
        update_next(name, next_run_cst(job["schedule"]),
                    last_run_at=datetime.now(timezone.utc))
    return {"name": name, "status": status, "exit_code": code,
            "duration_ms": ms, "stdout_tail": _tail(out),
            "stderr_tail": _tail(err)}


# ---------------------------------------------------------------- cmds

def cmd_create(args):
    ensure_schema()
    env = _parse_env(args.env)
    res = create_job(
        args.name, args.schedule, args.command,
        container=args.container, working_dir=args.dir, env=env,
        timeout_seconds=args.timeout, notes=args.notes,
    )
    res["job"] = _job_view(res["job"])
    _ok(res)


def cmd_list(args):
    ensure_schema()
    jobs = [_job_view(j) for j in list_jobs(include_disabled=args.all)]
    _ok({"jobs": jobs, "count": len(jobs)})


def cmd_update(args):
    ensure_schema()
    job = get_job(args.name)
    if job is None:
        _fail(f"job {args.name!r} not found")
    schedule = args.schedule or job["schedule"]
    command = args.command or job["command"]
    env = _parse_env(args.env) if args.env else job.get("env") or {}
    if args.schedule and args.schedule != job["schedule"]:
        next_at = next_run_cst(args.schedule)
    else:
        next_at = datetime.fromisoformat(job["next_run_at"]) if job["next_run_at"] else None
    res = create_job(
        args.name, schedule, command,
        container=args.container if args.container is not None else job["container"],
        working_dir=args.dir if args.dir is not None else job["working_dir"],
        env=env,
        timeout_seconds=args.timeout or job["timeout_seconds"],
        notes=args.notes if args.notes is not None else job["notes"],
        next_run_at=next_at,
    )
    if args.enable:
        set_enabled(args.name, True)
    if args.disable:
        set_enabled(args.name, False)
    res["job"] = _job_view(get_job(args.name))
    _ok(res)


def cmd_enable(args):
    ensure_schema()
    if not set_enabled(args.name, True):
        _fail(f"job {args.name!r} not found")
    _ok({"name": args.name, "enabled": True})


def cmd_disable(args):
    ensure_schema()
    if not set_enabled(args.name, False):
        _fail(f"job {args.name!r} not found")
    _ok({"name": args.name, "enabled": False})


def cmd_remove(args):
    ensure_schema()
    if not delete_job(args.name):
        _fail(f"job {args.name!r} not found")
    _ok({"removed": args.name})


def cmd_run(args):
    ensure_schema()
    _ok(_trigger(args.name))


def _daemon_alive():
    try:
        with open(PID_FILE) as f:
            pid = int(f.read().strip())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def cmd_status(args):
    ensure_schema()
    pid = _daemon_alive()
    jobs = [_job_view(j) for j in list_jobs()]
    _ok({
        "daemon": {"alive": pid is not None, "pid": pid,
                   "pid_file": PID_FILE, "log": LOG_FILE},
        "timezone": "America/Chicago (CST/CDT)",
        "jobs": jobs,
    })


def cmd_daemon(args):
    ensure_schema()
    existing = _daemon_alive()
    if existing:
        _fail(f"daemon already running (pid {existing})")
    with open(PID_FILE, "w") as f:
        f.write(str(os.getpid()))

    def _shutdown(signum, frame):
        try:
            os.remove(PID_FILE)
        except OSError:
            pass
        sys.exit(0)
    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    def log(msg):
        line = f"{datetime.now(timezone.utc).isoformat()} {msg}"
        with open(LOG_FILE, "a") as f:
            f.write(line + "\n")

    log(f"daemon started pid={os.getpid()} interval={args.interval}s")
    while True:
        now = datetime.now(timezone.utc)
        for job in list_jobs(include_disabled=False):
            nxt = job.get("next_run_at")
            if not nxt:
                continue
            due_at = datetime.fromisoformat(nxt)
            if due_at > now:
                continue
            try:
                new_next = next_run_cst(job["schedule"])
            except ValueError as e:
                log(f"job {job['name']}: bad schedule, skipping: {e}")
                continue
            if claim_job(job["id"], due_at, new_next):
                log(f"job {job['name']}: firing (next {new_next.isoformat()})")
                status, code, out, err, ms = _run_command(job)
                record_run(job["id"], status, exit_code=code,
                           stdout_tail=_tail(out), stderr_tail=_tail(err),
                           duration_ms=ms)
                log(f"job {job['name']}: {status} (exit={code}, {ms}ms)")
            else:
                log(f"job {job['name']}: claim lost (already advanced)")
        time.sleep(args.interval)


def main():
    p = argparse.ArgumentParser(prog="cron_tool.py")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_job_args(sp, name_required=True):
        if name_required:
            sp.add_argument("name")
        sp.add_argument("--schedule", default=None,
                        help="5-field cron: MIN HOUR DOM MON DOW (America/Chicago)")
        sp.add_argument("--command", default=None)
        sp.add_argument("--container", default=None,
                        help="reserved: target container name (passthrough)")
        sp.add_argument("--dir", default=None, help="working directory")
        sp.add_argument("--env", action="append", default=[], metavar="K=V")
        sp.add_argument("--timeout", type=int, default=300,
                        help="per-run timeout seconds (default 300)")
        sp.add_argument("--notes", default=None)

    pc = sub.add_parser("create")
    pc.add_argument("name")
    pc.add_argument("--schedule", required=True)
    pc.add_argument("--command", required=True)
    pc.add_argument("--container", default=None)
    pc.add_argument("--dir", default=None)
    pc.add_argument("--env", action="append", default=[], metavar="K=V")
    pc.add_argument("--timeout", type=int, default=300)
    pc.add_argument("--notes", default=None)
    pc.set_defaults(fn=cmd_create)

    pl = sub.add_parser("list")
    pl.add_argument("--all", action="store_true",
                    help="include disabled jobs")
    pl.set_defaults(fn=lambda a: cmd_list(a))

    pu = sub.add_parser("update")
    pu.add_argument("name")
    pu.add_argument("--schedule", default=None)
    pu.add_argument("--command", default=None)
    pu.add_argument("--container", default=None)
    pu.add_argument("--dir", default=None)
    pu.add_argument("--env", action="append", default=[], metavar="K=V")
    pu.add_argument("--timeout", type=int, default=None)
    pu.add_argument("--notes", default=None)
    pu.add_argument("--enable", action="store_true")
    pu.add_argument("--disable", action="store_true")
    pu.set_defaults(fn=cmd_update)

    pe = sub.add_parser("enable");  pe.add_argument("name")
    pe.set_defaults(fn=cmd_enable)
    pd = sub.add_parser("disable"); pd.add_argument("name")
    pd.set_defaults(fn=cmd_disable)
    pr = sub.add_parser("remove");  pr.add_argument("name")
    pr.set_defaults(fn=cmd_remove)
    prun = sub.add_parser("run");   prun.add_argument("name")
    prun.set_defaults(fn=cmd_run)

    ps = sub.add_parser("status");  ps.set_defaults(fn=cmd_status)

    pdm = sub.add_parser("daemon")
    pdm.add_argument("--interval", type=int, default=15,
                     help="poll interval seconds (default 15)")
    pdm.set_defaults(fn=cmd_daemon)

    args = p.parse_args()
    try:
        args.fn(args)
    except SystemExit:
        raise
    except Exception as e:
        _fail(str(e))


if __name__ == "__main__":
    main()
