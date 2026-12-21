import asyncio
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

import docker
import psutil
from fastmcp import FastMCP

import fnmatch
import platform

SANDBOX_ROOT = Path("/ai-platform").resolve()

TOOLS_DIR = "/ai-platform/tools"
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

from memory_store import (
    async_add,
    async_digest,
    async_list,
    async_promote,
    async_recall,
    async_stats,
)

from knowledge_memory import (
    agent_pref_add as km_agent_pref_add,
    agent_pref_recall as km_agent_pref_recall,
    episodic_memory_recall as km_episodic_memory_recall,
    kb_ingest_path as km_kb_ingest_path,
    kb_search as km_kb_search,
)

from wikipedia_tool import search_wikipedia, extract_wikipedia_tables, wiki_ingest_article
from conversation_insights import extract_session, resolve_session
from web_search_tool import web_search, web_fetch_url

from robinhood_tools import (
    sim_get_account,
    sim_place_order,
    sim_get_order_history,
    sim_manage_watchlist,
    sim_get_stored_historicals,
    rh_query_slice,
)

mcp = FastMCP("ARIA-tools")

MEMORY_STORE_CLI = "/ai-platform/tools/memory_store.py"
PG_SCHEMA_CLI = "/ai-platform/tools/pg_schema.py"
PG_QUERY_CLI = "/ai-platform/tools/pg_query.py"
CRON_CLI = "/ai-platform/tools/cron_tool.py"
SKILLS_ROOT = Path("/ai-platform/skills").resolve()
WORKSPACE_DIR = "/ai-platform/workspace/"
CHECKPOINT_PATH = os.path.join(WORKSPACE_DIR, "_checkpoint.json")
NOTES_DIR = os.path.join(WORKSPACE_DIR, "notes/")
TMP_DIR = os.path.join(WORKSPACE_DIR, "tmp/")

def _memory_run(*args: str) -> dict[str, Any]:
    """Run the memory_store CLI and parse its JSON output."""
    cmd = ["python3", MEMORY_STORE_CLI, *[str(a) for a in args]]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if proc.returncode != 0:
        raise RuntimeError(f"memory_store {args[0]} failed: {proc.stderr.strip()[:500]}")
    return json.loads(proc.stdout)

mcp.tool()(search_wikipedia)
mcp.tool()(extract_wikipedia_tables)
mcp.tool()(wiki_ingest_article)
mcp.tool()(web_search)
mcp.tool()(web_fetch_url)

mcp.tool()(sim_get_account)
mcp.tool()(sim_place_order)
mcp.tool()(sim_get_order_history)
mcp.tool()(sim_manage_watchlist)
mcp.tool()(sim_get_stored_historicals)
mcp.tool()(rh_query_slice)

@mcp.tool()
async def memory_add(
    text: str,
    user: str = "zakk",
    source: str = "manual",
    no_refresh: bool = False,
) -> dict[str, Any]:
    """Store a durable user preference/observation in the user-memory store.

    Use for stable facts (preferences, stack, conventions). Auto-refreshes the
    LLM digest when the pending-observation trigger is hit. Returns status JSON.
    """
    return await async_add(text=text, user=user, source=source, no_refresh=no_refresh)

@mcp.tool()
async def memory_recall(
    query: str,
    user: str = "zakk",
    top_k: int = 5,
) -> dict[str, Any]:
    """Two-stage retrieval (bge-m3 recall + bge-reranker-large rerank) over stored user memory.

    Returns reranked observations plus the current digest when fresh.
    """
    return await async_recall(query=query, user=user, top_k=top_k)

@mcp.tool()
async def memory_digest(user: str = "zakk", force: bool = False) -> dict[str, Any]:
    """(Re)generate the LLM digest of stored user preferences. Skips unless forced or trigger hit."""
    return await async_digest(user=user, force=force)

@mcp.tool()
async def memory_stats(user: str = "zakk") -> dict[str, Any]:
    """Counts per kind, pending observations since last digest, and last digest timestamp."""
    return await async_stats(user=user)

@mcp.tool()
async def memory_list(
    user: str = "zakk",
    kind: str = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """List stored memory items (optionally filtered by kind: observation|digest), newest first."""
    return await async_list(user=user, kind=kind, limit=limit)

@mcp.tool()
async def memory_promote(pg_id: int) -> dict[str, Any]:
    """Promote a confirmed transient observation to stable (confidence 1.0).

    Use when Zakk explicitly confirms a transient fact. Takes the PG id from
    memory_list; updates the PG row and syncs the matching Qdrant point payload.
    """
    return await async_promote(pg_id=pg_id)

@mcp.tool()
async def agent_pref_add(
    text: str,
    category: str = "workflow",
    agent_id: str = "aria_core",
    stability: str = "stable",
    confidence: float = 1.0,
) -> dict[str, Any]:
    """Store a durable operational rule, tool heuristic, or learned habit for ARIA.

    Categories: 'tool_rule' | 'style' | 'workflow' | 'recovery'.
    Deduplicates automatically against existing agent rules (cosine > 0.92).
    """
    return await km_agent_pref_add(
        text=text,
        category=category,
        agent_id=agent_id,
        stability=stability,
        confidence=confidence,
    )

@mcp.tool()
async def agent_pref_recall(
    query: str,
    agent_id: str = "aria_core",
    category: str = None,
    top_k: int = 5,
) -> dict[str, Any]:
    """Hybrid dense+sparse recall + rerank over ARIA's stored operational rules and habits.

    Call before writing SQL, running multi-step tool workflows, or modifying platform files.
    """
    return await km_agent_pref_recall(
        query=query,
        agent_id=agent_id,
        category=category,
        top_k=top_k,
    )

@mcp.tool()
async def episodic_memory_recall(
    query: str,
    session_id: str = None,
    role: str = None,
    user_id: str = "zakk",
    top_k: int = 8,
) -> dict[str, Any]:
    """Search past conversation turns and tool outputs across sessions using hybrid dense+sparse retrieval.

    Filter optionally by `session_id` or `role` ('user'|'assistant'|'tool').
    Use when recalling prior debugging steps, decisions, or context beyond the active window.
    """
    return await km_episodic_memory_recall(
        query=query,
        session_id=session_id,
        role=role,
        user_id=user_id,
        top_k=top_k,
    )

@mcp.tool()
async def kb_ingest_path(
    target_path: str,
    domain: str = "general",
    sub_domain: str = "general",
    chunk_size: int = 1200,
    overlap: int = 200,
    force: bool = False,
    extensions: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Ingest a file or directory inside /ai-platform into the static Qdrant `knowledge_base`.

    When target_path is a directory and sub_domain is 'general', subdirectories are
    auto-inferred as sub_domain names. Skips unchanged chunks via SHA-256 unless force=True.
    """
    resolved = _resolve_sandbox_path(target_path)
    return await km_kb_ingest_path(
        target_path=str(resolved),
        domain=domain,
        sub_domain=sub_domain,
        chunk_size=chunk_size,
        overlap=overlap,
        force=force,
        extensions=extensions,
    )

@mcp.tool()
async def kb_search(
    query: str,
    domain: str = None,
    sub_domain: str = None,
    top_k: int = 6,
) -> dict[str, Any]:
    """Hybrid dense+sparse search + bge-reranker-large over the static `knowledge_base` collection.

    Optionally filter by `domain` and/or `sub_domain`. Use first for platform architecture,
    internal mesh URLs, local docs, and reference manuals.
    """
    return await km_kb_search(
        query=query,
        domain=domain,
        sub_domain=sub_domain,
        top_k=top_k,
    )

@mcp.tool()
async def extract_session_insights(
    session_id: str,
    user: str = "zakk",
    no_refresh: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Extract durable user preferences and facts from one archived conversation session.

    Requires a session_id (full ID or unique prefix). Set dry_run=True to preview
    extracted facts without storing them in Postgres or Qdrant.
    """
    full_sid = await asyncio.to_thread(resolve_session, session_id)
    if not full_sid:
        return {"error": f"No conversation session matching '{session_id}'."}
    return await extract_session(
        session_id=full_sid,
        user=user,
        no_refresh=no_refresh,
        dry_run=dry_run,
    )

@mcp.tool()
def list_existing_skills() -> list[dict[str, str]]:
    """Lists all installed skills and their YAML descriptions to prevent duplicates."""
    if not SKILLS_ROOT.exists():
        return []

    skills = []
    for skill_dir in sorted(SKILLS_ROOT.iterdir()):
        skill_file = skill_dir / "SKILL.md"
        if skill_dir.is_dir() and skill_file.exists():
            content = skill_file.read_text(encoding="utf-8")
            desc_match = re.search(
                r"description:\s*>?\s*(.+?)(?=\n[a-z_]+:|\n---)", content, re.DOTALL
            )
            description = (
                " ".join(desc_match.group(1).split()) if desc_match else "No description"
            )
            skills.append({"name": skill_dir.name, "description": description})
    return skills

@mcp.tool()
def write_skill_file(
    skill_name: str, content: str, subpath: str = "SKILL.md"
) -> str:
    """
    Safely writes a SKILL.md or supporting file inside the skills/<skill_name>/ directory.
    """
    if not re.match(r"^[a-z0-9]+(-[a-z0-9]+)*$", skill_name):
        raise ValueError("skill_name must be lowercase kebab-case (e.g., 'data-cleaner').")

    target_dir = (SKILLS_ROOT / skill_name).resolve()
    target_file = (target_dir / subpath).resolve()

    # Prevent directory traversal outside ./skills/
    if not str(target_file).startswith(str(SKILLS_ROOT)):
        raise PermissionError("Path traversal detected. Writes must stay inside ./skills/.")
    
    target_file.parent.mkdir(parents=True, exist_ok=True)
    target_file.write_text(content.strip() + "\n", encoding="utf-8")
    return f"Successfully wrote {target_file.relative_to(SKILLS_ROOT.parent)}"

@mcp.tool()
def dump_to_tmp(name: str, content: str) -> str:
    """Write large blocks of data to the tmp directory to preserve context."""
    os.makedirs(TMP_DIR, exist_ok=True)
    clean_name = "".join(c for c in name if c.isalnum() or c in ("-", ".", "_")).strip() or "dump"
    file_path = os.path.join(TMP_DIR, f"{clean_name}.md")
    with open(file_path, "w", encoding="utf-8") as f:
        f.write(content)
    return file_path

@mcp.tool()
def add_note(content: str) -> str:
    """Append content to today's note file in the notes directory."""
    os.makedirs(NOTES_DIR, exist_ok=True)
    today = datetime.now().strftime("%Y-%m-%d")
    file_path = os.path.join(NOTES_DIR, f"{today}.md")
    with open(file_path, "a", encoding="utf-8") as f:
        f.write(f"### {datetime.now().strftime('%H:%M:%S')}\n")
        f.write(content + "\n\n")
    return file_path

@mcp.tool()
def update_checkpoint(key: str, value: Any) -> str:
    """Update a specific key in the checkpoint and return the file path."""
    if not os.path.exists(CHECKPOINT_PATH):
        with open(CHECKPOINT_PATH, 'w') as f:
            json.dump({"last_updated": str(datetime.now()), "active_project": "none"}, f)
    
    with open(CHECKPOINT_PATH, 'r') as f:
        data = json.load(f)
    
    data[key] = value
    data["last_updated"] = str(datetime.now())
    
    with open(CHECKPOINT_PATH, 'w') as f:
        json.dump(data, f, indent=4)
    
    return CHECKPOINT_PATH
    
@mcp.tool()
def pg_list_tables(schema: str = "public", pattern: str = None) -> Any:
    """List real tables in the ai_platform Postgres DB (name, size, row estimate).

    ALWAYS call this (or pg_describe_table) before writing SQL — never guess
    table names. `pattern` is a glob filter (e.g. 'conv*').
    """
    cmd = ["list", "--schema", schema]
    if pattern:
        cmd += ["--pattern", pattern]
    proc = subprocess.run(["python3", PG_SCHEMA_CLI, *cmd],
                          capture_output=True, text=True, timeout=60)
    return json.loads(proc.stdout) if proc.stdout.strip() else {
        "error": proc.stderr.strip()[:500]}

@mcp.tool()
def pg_describe_table(table: str, schema: str = "public") -> Any:
    """Full schema of one table: columns (name, type, not_null, default),
    primary key, FKs, unique/check constraints, indexes, comments.

    Run this before querying a table you haven't inspected this session —
    the column list in the output is the ground truth for SQL.
    """
    proc = subprocess.run(["python3", PG_SCHEMA_CLI, "describe", table,
                           "--schema", schema],
                          capture_output=True, text=True, timeout=60)
    return json.loads(proc.stdout) if proc.stdout.strip() else {
        "error": proc.stderr.strip()[:500]}

@mcp.tool()
def pg_fk_map(table: str = None) -> Any:
    """Foreign-key join map: for each table (or one table), which columns
    reference which table.column. Use to build correct JOINs.
    """
    cmd = ["fks"]
    if table:
        cmd.append(table)
    proc = subprocess.run(["python3", PG_SCHEMA_CLI, *cmd],
                          capture_output=True, text=True, timeout=60)
    return json.loads(proc.stdout) if proc.stdout.strip() else {
        "error": proc.stderr.strip()[:500]}

@mcp.tool()
def pg_query(sql: str, limit: int = 1000, write: bool = False,
             out_file: str = None) -> Any:
    """Run SQL against the ai_platform Postgres DB (safe, gated runner).

    Read mode (default): SELECT/WITH/VALUES only, read-only connection.
    write=True: also allows INSERT/UPDATE/DELETE (no DDL ever).
    Multi-statement batches allowed (separated by ';') — atomic.
    SELECT results capped at `limit` rows (max 5000); DML capped at 1000
    affected rows per statement (exceeding rolls back the batch).
    If `out_file` is given, full JSON goes to that file and a summary returns.
    On error the JSON includes a `hint` (e.g. which tool to re-inspect with).
    """
    cmd = ["run", sql, "--limit", str(max(1, min(int(limit), 5000)))]
    if write:
        cmd.append("--write")
    if out_file:
        cmd += ["--out", out_file]
    proc = subprocess.run(["python3", PG_QUERY_CLI, *cmd],
                          capture_output=True, text=True, timeout=300)
    return json.loads(proc.stdout) if proc.stdout.strip() else {
        "error": proc.stderr.strip()[:500]}

@mcp.tool()
def cron_create(name: str, schedule: str, command: str, env: list[str] = None,
                dir: str = None, timeout: int = 300, notes: str = None) -> Dict[str, Any]:
    """Create (or upsert) a cron job in the ai_platform database.

    `schedule` is a 5-field cron expression 'MIN HOUR DOM MON DOW' authored in
    America/Chicago (CST/CDT). `command` is a shell command line. `env` is a
    list of 'K=V' strings. The job is written to cron_jobs and its next fire
    time is computed and stored. Returns the action (created|updated) and job.
    """
    cmd = ["create", name, "--schedule", schedule, "--command", command]
    for pair in (env or []):
        cmd += ["--env", pair]
    if dir:
        cmd += ["--dir", dir]
    cmd += ["--timeout", str(timeout)]
    if notes:
        cmd += ["--notes", notes]
    return _cron_run(*cmd)

@mcp.tool()
def cron_list(include_disabled: bool = True) -> Dict[str, Any]:
    """List cron jobs (disabled included by default). Returns jobs with CST
    display times and run counters."""
    cmd = ["list"]
    if include_disabled:
        cmd.append("--all")
    return _cron_run(*cmd)

@mcp.tool()
def cron_enable(name: str) -> Dict[str, Any]:
    """Enable a cron job so the daemon will fire it on schedule."""
    return _cron_run("enable", name)

@mcp.tool()
def cron_disable(name: str) -> Dict[str, Any]:
    """Disable a cron job (kept in the DB, not fired)."""
    return _cron_run("disable", name)

@mcp.tool()
def cron_run(name: str) -> Dict[str, Any]:
    """Trigger a cron job immediately (recorded in cron_job_runs)."""
    return _cron_run("run", name)

@mcp.tool()
def cron_remove(name: str) -> Dict[str, Any]:
    """Delete a cron job and its run history."""
    return _cron_run("remove", name)

@mcp.tool()
def cron_status() -> Dict[str, Any]:
    """Daemon liveness (pid/log) plus per-job summary and the scheduler
    timezone (America/Chicago)."""
    return _cron_run("status")

def _cron_run(*args: str) -> Dict[str, Any]:
    """Run the cron_tool CLI and parse its JSON output."""
    proc = subprocess.run(["python3", CRON_CLI, *[str(a) for a in args]],
                          capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        try:
            return json.loads(proc.stdout)
        except Exception:
            raise RuntimeError(f"cron_tool failed: {proc.stderr.strip()[:500]}")
    return json.loads(proc.stdout)

@mcp.tool()
def get_vram_usage() -> Dict[str, Any]:
    """Collects VRAM usage via nvidia-smi, system memory via psutil, and active containers via the Docker SDK."""
    
    stats: Dict[str, Any] = {
        "gpu_info": [],
        "system_info": {},
        "docker_info": [],
    }

    # 1. Fetch NVIDIA VRAM Info
    try:
        cmd = ["nvidia-smi", "--query-gpu=name,memory.total,memory.used", "--format=csv,noheader,nounit"]
        output = subprocess.check_output(cmd, timeout=5).decode("utf-8").strip()
        for line in output.splitlines():
            parts = line.split(",")
            if len(parts) >= 3:
                stats["gpu_info"].append({
                    "name": parts[0].strip(),
                    "total_mb": int(parts[1].strip()),
                    "used_mb": int(parts[2].strip()),
                })
    except Exception as e:
        stats["gpu_error"] = f"nvidia-smi failed: {e}"

    # 2. Fetch System RAM Info
    mem = psutil.virtual_memory()
    stats["system_info"] = {
        "total_mb": mem.total // (1024 * 1024),
        "used_mb": mem.used // (1024 * 1024),
        "percent": mem.percent,
    }

    # 3. Fetch Docker Container Info
    try:
        client = docker.from_env()
        for container in client.containers.list():
            stats["docker_info"].append({
                "name": container.name,
                "status": container.status,
                "image": container.image.tags[0] if container.image.tags else "unknown",
            })
    except Exception as e:
        stats["docker_error"] = f"Docker SDK failed: {e}"

    return stats

def _resolve_sandbox_path(path_str: str) -> Path:
    """Resolve paths relative to /ai-platform and block directory traversal."""
    candidate = Path(path_str)
    if not candidate.is_absolute():
        candidate = SANDBOX_ROOT / candidate
    resolved = candidate.resolve()
    if resolved != SANDBOX_ROOT and SANDBOX_ROOT not in resolved.parents:
        raise PermissionError(f"Access denied outside {SANDBOX_ROOT}: {path_str}")
    return resolved

@mcp.tool()
def read_file(file_path: str, offset: int = 1, limit: int = 200) -> str:
    """Read lines from a file in /ai-platform (1-indexed offset, capped limit)."""
    target = _resolve_sandbox_path(file_path)
    if not target.is_file():
        return f"Error: File not found: {file_path}"

    start_idx = max(0, int(offset) - 1)
    max_lines = max(1, min(int(limit), 2000))
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    slice_lines = lines[start_idx : start_idx + max_lines]

    numbered = [
        f"{idx + start_idx + 1}: {line}" for idx, line in enumerate(slice_lines)
    ]
    header = f"File: {target} (lines {start_idx + 1}-{start_idx + len(slice_lines)} of {len(lines)})"
    return header + "\n" + "\n".join(numbered)

@mcp.tool()
def write_file(file_path: str, content: str) -> str:
    """Create or overwrite a file in /ai-platform."""
    target = _resolve_sandbox_path(file_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"Successfully wrote {len(content)} bytes to {target}"

@mcp.tool()
def edit_file(file_path: str, old_string: str, new_string: str) -> str:
    """Replace an exact occurrence of old_string with new_string in a file."""
    target = _resolve_sandbox_path(file_path)
    if not target.is_file():
        return f"Error: File not found: {file_path}"

    text = target.read_text(encoding="utf-8")
    count = text.count(old_string)
    if count == 0:
        return f"Error: old_string not found in {file_path}"
    if count > 1:
        return f"Error: old_string appears {count} times in {file_path}; provide more surrounding context."

    updated = text.replace(old_string, new_string, 1)
    target.write_text(updated, encoding="utf-8")
    return f"Successfully edited {target}"

@mcp.tool()
def file_glob_search(pattern: str, path: str = "/ai-platform") -> list[str]:
    """Find files matching a glob pattern inside /ai-platform."""
    base = _resolve_sandbox_path(path)
    if not base.exists():
        return []

    ignored = {".git", "__pycache__", "node_modules", ".venv", "venv"}
    matches: list[str] = []
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in ignored]
        for fname in files:
            full_path = Path(root) / fname
            rel_path = str(full_path.relative_to(base))
            if fnmatch.fnmatch(fname, pattern) or fnmatch.fnmatch(rel_path, pattern):
                matches.append(str(full_path))
                if len(matches) >= 500:
                    return matches
    return sorted(matches)

@mcp.tool()
def grep_search(
    pattern: str,
    path: str = "/ai-platform",
    glob: str = "*",
    case_sensitive: bool = True,
) -> list[dict[str, Any]]:
    """Search file contents using a regex pattern inside /ai-platform."""
    base = _resolve_sandbox_path(path)
    flags = 0 if case_sensitive else re.IGNORECASE
    regex = re.compile(pattern, flags)

    ignored = {".git", "__pycache__", "node_modules", ".venv", "venv"}
    results: list[dict[str, Any]] = []

    files_to_scan = [base] if base.is_file() else []
    if base.is_dir():
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in ignored]
            for fname in files:
                if fnmatch.fnmatch(fname, glob):
                    files_to_scan.append(Path(root) / fname)

    for fpath in files_to_scan:
        try:
            text = fpath.read_text(encoding="utf-8")
        except Exception:
            continue
        for line_no, line in enumerate(text.splitlines(), start=1):
            if regex.search(line):
                results.append(
                    {
                        "file": str(fpath),
                        "line": line_no,
                        "text": line[:300],
                    }
                )
                if len(results) >= 200:
                    return results
    return results

@mcp.tool()
async def exec_shell_command(
    command: str,
    cwd: str = "/ai-platform",
    timeout: int = 60,
) -> dict[str, Any]:
    """Execute a shell command inside the open-terminal sandbox."""
    work_dir = _resolve_sandbox_path(cwd)
    proc = await asyncio.create_subprocess_shell(
        command,
        cwd=str(work_dir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return {
            "exit_code": -1,
            "stdout": "",
            "stderr": f"Command timed out after {timeout}s",
        }

    return {
        "exit_code": proc.returncode,
        "stdout": stdout_b.decode("utf-8", errors="replace")[:16000],
        "stderr": stderr_b.decode("utf-8", errors="replace")[:8000],
    }

@mcp.tool()
def get_info() -> dict[str, Any]:
    """Return runtime environment, OS, CPU, RAM, and workspace info."""
    mem = psutil.virtual_memory()
    return {
        "hostname": platform.node(),
        "os": f"{platform.system()} {platform.release()}",
        "arch": platform.machine(),
        "python": platform.python_version(),
        "cwd": str(SANDBOX_ROOT),
        "cpu_count": os.cpu_count(),
        "ram_total_mb": mem.total // (1024 * 1024),
        "ram_available_mb": mem.available // (1024 * 1024),
        "timestamp": datetime.now().isoformat(),
    }

if __name__ == "__main__":
    mcp.run()