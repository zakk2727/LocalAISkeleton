---
name: cron-jobs
description: >
  Use this skill whenever a task needs a scheduled/recurring job: creating
  an automated cron job, listing or managing existing ones, triggering a
  job on demand, or checking the scheduler daemon. Jobs are stored in the
  ai_platform Postgres database (cron_jobs / cron_job_runs) so they survive
  container restarts, and every run is audited. Do not use for one-off
  commands (run them directly) or for sub-second timing (daemon polls every
  15 s by default).
version: 1.0.0
allowed_tools:
  - cron_create
  - cron_list
  - cron_enable
  - cron_disable
  - cron_run
  - cron_remove
  - cron_status
---

# Cron Jobs Standard Operating Procedure

## Ground rules

- **Schedules are 5-field cron** — `MIN HOUR DOM MON DOW` — authored in
  **America/Chicago (CST/CDT)**. The tool converts to UTC for storage and
  shows the CST time back at creation, so a job created for "9:00" fires
  at 9:00 local, DST included (zoneinfo handles the spring/fall shift).
- **Commands are shell command lines** executed via `/bin/bash -c`. They run
  in this container's environment. `--env K=V` adds variables for that run.
- **Every run is audited** in `cron_job_runs` (status, exit code, last 4 KB
  of stdout/stderr, duration). Job rows carry `run_count` / `fail_count` /
  `last_status`.
- **The registry is in Postgres** (`cron_jobs`, `cron_job_runs`). Deleting a
  job removes its run history too.

## Workflow

1. **Check before creating** — `cron_status` to see the daemon state and
   existing jobs; `cron_list` to avoid duplicates (names are unique;
   `cron_create` upserts on name).
2. **Create** — `cron_create name schedule command [env] [dir] [timeout]
   [notes]`. The response includes `next_run_cst` — confirm it matches the
   intent (e.g. "0 9 * * *" → 09:00 CST).
3. **Verify** — `cron_run name` triggers immediately and returns the run
   result; check `status`/`exit_code`/`stdout_tail`.
4. **Manage** — `cron_disable` / `cron_enable` keep the job but stop/start
   firing; `cron_remove` deletes it.

## Daemon

- The scheduler is a detached process: `python3 /ai-platform/tools/cron_tool.py
  daemon --interval 15`. It polls `cron_jobs` every 15 s, atomically claims
  due jobs (two daemons can't double-fire), runs them, and records the run.
- Liveness: `cron_status` → `daemon.alive` / `pid`. PID file:
  `/ai-platform/workspace/cron_scheduler.pid`. Log:
  `/ai-platform/logs/cron_scheduler.log`.
- **The daemon does not auto-start** when this container restarts (v1).
  After a container recreation, check `cron_status` and relaunch the daemon
  if `daemon.alive` is false. Jobs are safe in PG either way — they simply
  don't fire until the daemon is back.
- To stop: `kill <pid>` (SIGTERM removes the PID file).

## CLI (direct, for scripting)

```
python3 /ai-platform/tools/cron_tool.py create NAME --schedule "0 9 * * *" --command CMD
python3 /ai-platform/tools/cron_tool.py list [--all]
python3 /ai-platform/tools/cron_tool.py update NAME [--schedule ...] [--command ...] [--enable|--disable]
python3 /ai-platform/tools/cron_tool.py enable NAME | disable NAME | remove NAME
python3 /ai-platform/tools/cron_tool.py run NAME        # manual trigger
python3 /ai-platform/tools/cron_tool.py status
python3 /ai-platform/tools/cron_tool.py daemon [--interval 15]
```

All output is JSON on stdout; exit 0 on success, 1 on error.

## Failure handling

- A job that exits non-zero is recorded as `failure` with its `exit_code`;
  a job exceeding `--timeout` (default 300 s) is `timeout`. Neither stops
  subsequent runs — failures are counted (`fail_count`), not fatal.
- If a schedule is malformed, `cron_create` fails fast with the reason
  (croniter is the authority: range 0-59 minutes, 0-23 hours, etc.).

## Schema reference

- `cron_jobs`: id, name (UNIQUE), schedule, command, enabled, container
  (reserved passthrough), working_dir, env (jsonb), timeout_seconds,
  next_run_at, last_run_at, last_status, run_count, fail_count, notes,
  created_at, updated_at.
- `cron_job_runs`: id, job_id, started_at, finished_at, status
  (running|success|failure|timeout), exit_code, stdout_tail, stderr_tail,
  duration_ms.
