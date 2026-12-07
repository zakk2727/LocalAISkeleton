#!/usr/bin/env python3
"""conversation_ingest.py — import llama.app session exports into the conversation archive.

Storage:
  PG ai_platform.conversations        (one row per session, keyed by session_id)
  PG ai_platform.conversation_turns   (full-fidelity turns: content, reasoning, tool_calls, tool results)
  /ai-platform/data/conversation_attachments/<session8>/<name>  (attachment binaries)

Subcommands:
  import PATH [--user U]   import a .zip or a directory of .jsonl session exports
  list                     list archived sessions
  show SESSION_ID [--seq N]   dump session turns (content-only preview)

Idempotent: re-import of a session replaces its turns; attachment files are
reused when already present. All text fields pass through the secret scrubber.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import sys
import zipfile
from datetime import datetime, timezone

import psycopg2

CFG = {
    "pg": dict(
        host=os.environ.get("PG_HOST", "postgres-sql-db"),
        port=int(os.environ.get("PG_PORT", "5432")),
        dbname=os.environ.get("PG_DB", "ai_platform"),
        user=os.environ.get("PG_USER", "platform_dev"),
        password=os.environ.get("PG_PASS", "secure_dev_password"),
    ),
    "attachment_root": os.environ.get(
        "ATTACH_ROOT", "/ai-platform/data/conversation_attachments"),
    "log_file": "/ai-platform/logs/conversation_insights.log",
}

# ---------- secret scrubber (import-time, text fields only) ----------

_SCRUB_RULES = [
    # bearer tokens in headers
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~-]{12,}"), lambda m: "Bearer [REDACTED]"),
    # openai-style keys
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), lambda m: "[REDACTED]"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{16,}\b"), lambda m: "[REDACTED]"),
    # github tokens
    (re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"), lambda m: "[REDACTED]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), lambda m: "[REDACTED]"),
    (re.compile(r"\bgho_[A-Za-z0-9]{20,}\b"), lambda m: "[REDACTED]"),
    (re.compile(r"\bghs_[A-Za-z0-9]{20,}\b"), lambda m: "[REDACTED]"),
    # aws
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), lambda m: "[REDACTED]"),
    # google api keys
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"), lambda m: "[REDACTED]"),
    # slack
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), lambda m: "[REDACTED]"),
    # jwt
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), lambda m: "[REDACTED]"),
    # quoted assignment values: password="..." / token: '...'
    (re.compile(
        r"(?i)\b(password|passwd|passphrase|api_?key|apikey|secret|access_?key|"
        r"auth_?token|session_?token|client_?secret)\b(\s*[:=]{1,2}\s*[\"'])([^\"']{6,80})([\"'])"),
     lambda m: m.group(1) + m.group(2) + "[REDACTED]" + m.group(4)),
    # url-embedded credentials  scheme://user:pass@host
    (re.compile(r"\b([a-z][a-z0-9+.-]*://)[^/@\s]{2,}:[^@\s]+@"), lambda m: m.group(1) + "[REDACTED]@"),
    # password=/token=/secret: value  (keyword preserved, value redacted)
    (re.compile(
        r"(?i)\b(password|passwd|passphrase|api_?key|apikey|secret|access_?key|"
        r"auth_?token|session_?token|client_?secret)\b"
        r"(\s*[:=]{1,2}\s*[\"']?|\"?\s*[:=]\s*\"?)"
        r"([A-Za-z0-9@._/+~-]{8,64})"),
     lambda m: m.group(1) + m.group(2) + "[REDACTED]"),
]


def scrub(text):
    """Redact secret-looking values. Returns (text, n_redactions)."""
    if not text:
        return text or "", 0
    hits = 0
    for pat, rep in _SCRUB_RULES:
        text, n = pat.subn(lambda m: rep(m) if callable(rep) else rep, text)
        hits += n
    return text, hits


# ---------- parse ----------

def iter_jsonl_entries(path, opener):
    """Yield (filename, [parsed lines]) for each .jsonl in zip or dir."""
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            for name in z.namelist():
                if name.endswith(".jsonl"):
                    yield name, z.read(name).decode("utf-8", errors="replace").splitlines()
    else:
        for name in sorted(os.listdir(path)):
            if name.endswith(".jsonl"):
                with open(os.path.join(path, name), encoding="utf-8", errors="replace") as f:
                    yield name, f.read().splitlines()


def parse_session(lines):
    """Parse llama.app JSONL -> (header, [message dicts in file order])."""
    header, messages = None, []
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        obj = json.loads(line)
        if obj.get("type") == "session":
            header = obj
        elif obj.get("type") == "message":
            messages.append(obj["message"])
    return header, messages


# ---------- attachments ----------

def safe_name(name):
    base = os.path.basename(str(name).strip()) or "attachment"
    return re.sub(r"[^A-Za-z0-9._-]", "_", base) or "attachment"


def store_attachments(session_id, messages):
    """Write attachment binaries to disk; return (per-msg attachment meta lists, reused, new)."""
    sdir = os.path.join(CFG["attachment_root"], session_id[:8])
    os.makedirs(sdir, exist_ok=True)
    per_msg, reused, new = {}, 0, 0
    for m in messages:
        metas = []
        for att in (m.get("extra") or []):
            meta = {k: att.get(k) for k in ("type", "mimeType", "name", "size") if att.get(k)}
            fname = safe_name(att.get("name") or "attachment")
            fpath = os.path.join(sdir, fname)
            if os.path.exists(fpath):
                reused += 1
            else:
                with open(fpath, "wb") as f:
                    if "base64Data" in att:
                        f.write(base64.b64decode(att["base64Data"]))
                    else:
                        f.write(str(att.get("content") or "").encode("utf-8"))
                new += 1
            meta["relpath"] = os.path.relpath(fpath, CFG["attachment_root"])
            meta["sha256"] = hashlib.sha256(open(fpath, "rb").read()).hexdigest()
            metas.append(meta)
        if metas:
            per_msg[m.get("id")] = metas
    return per_msg, reused, new


# ---------- db ----------

def pg_connect():
    con = psycopg2.connect(**CFG["pg"])
    con.autocommit = True
    return con


def import_session(con, session_id, user, source_file, header, messages, log):
    cur = con.cursor()
    started = min((m.get("timestamp") for m in messages if m.get("timestamp")), default=None)
    last_mod = header.get("lastModified")
    meta = {
        "harness": header.get("harness"),
        "reasoningEffort": header.get("reasoningEffort"),
        "lastModified": last_mod,
        "currNode": header.get("currNode"),
        "source_file": source_file,
    }
    cur.execute(
        """INSERT INTO conversations (session_id, user_id, source, name,
               started_at, last_turn_at, metadata)
           VALUES (%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT (session_id) DO UPDATE SET
               user_id = EXCLUDED.user_id,
               name = EXCLUDED.name,
               last_turn_at = EXCLUDED.last_turn_at,
               metadata = EXCLUDED.metadata""",
        (session_id, user, "llama.app", header.get("name"),
         datetime.fromtimestamp(started / 1000, timezone.utc) if started else None,
         datetime.fromtimestamp(last_mod / 1000, timezone.utc) if last_mod else None,
         json.dumps(meta)))
    # replace turns (idempotent)
    cur.execute("DELETE FROM conversation_turns WHERE session_id = %s", (session_id,))
    per_msg_atts, att_reused, att_new = store_attachments(session_id, messages)
    for seq, m in enumerate(messages):
        content, c_hits = scrub(m.get("content") or "")
        reasoning, r_hits = scrub(m.get("reasoningContent"))
        tool_calls_json = None
        if m.get("toolCalls"):
            tool_calls = []
            for tc in m["toolCalls"]:
                fn = tc.get("function") or {}
                args = fn.get("arguments")
                try:
                    args = json.loads(args) if isinstance(args, str) else args
                except (ValueError, TypeError):
                    pass
                tool_calls.append({"id": tc.get("id"), "name": fn.get("name"),
                                  "arguments": args})
            tool_calls_json = scrub(json.dumps(tool_calls))[0]
        hits = c_hits + r_hits
        role = m.get("role")
        if role not in ("user", "assistant", "tool", "system"):
            role = "system"
        ts = m.get("timestamp")
        cur.execute(
            """INSERT INTO conversation_turns
               (session_id, seq, msg_id, parent_id, role, content, reasoning,
                tool_calls, tool_call_id, attachments, model, created_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (session_id, seq, m.get("id"), m.get("parent"), role,
             content if content else None, reasoning if reasoning else None,
             tool_calls_json, m.get("toolCallId"),
             json.dumps(per_msg_atts.get(m.get("id"), [])), m.get("model"),
             datetime.fromtimestamp(ts / 1000, timezone.utc) if ts else None))
    log(f"session {session_id[:8]}: {len(messages)} turns, attachments reused={att_reused} new={att_new}")
    return len(messages), att_reused + att_new


# ---------- commands ----------

def cmd_import(args):
    con = pg_connect()
    os.makedirs(os.path.dirname(CFG["log_file"]), exist_ok=True)
    results = []
    for name, lines in iter_jsonl_entries(args.path, None):
        header, messages = parse_session(lines)
        if header is None:
            continue
        n, atts = import_session(con, header["id"], args.user, name, header, messages,
                                 log=lambda *a: None)
        results.append({"session": header["id"][:8], "name": header.get("name"),
                        "turns": n, "attachments": atts})
    with open(CFG["log_file"], "a") as lf:
        for r in results:
            lf.write(f"{datetime.now(timezone.utc).isoformat()} import {r['session']} "
                     f"turns={r['turns']}\n")
    print(json.dumps({"status": "imported", "sessions": results}, ensure_ascii=False))


def cmd_list(_args):
    con = pg_connect()
    cur = con.cursor()
    cur.execute("""SELECT c.session_id, c.user_id, c.name, c.metadata->>'source_file',
                          c.last_turn_at, count(t.id)
                   FROM conversations c
                   LEFT JOIN conversation_turns t ON t.session_id = c.session_id
                   GROUP BY c.session_id, c.user_id, c.name, c.metadata, c.last_turn_at
                   ORDER BY c.last_turn_at DESC""")
    rows = [{"session": r[0][:8], "user": r[1], "name": (r[2] or "")[:60],
             "last_turn_at": str(r[4]), "turns": r[5]} for r in cur.fetchall()]
    con.close()
    print(json.dumps({"sessions": rows}, ensure_ascii=False))


def cmd_show(args):
    con = pg_connect()
    cur = con.cursor()
    cur.execute("SELECT session_id FROM conversations WHERE session_id = %s OR session_id LIKE %s",
                (args.session_id, args.session_id + "%"))
    row = cur.fetchone()
    if row is None:
        print(json.dumps({"error": f"no session with id/prefix {args.session_id}"}))
        con.close()
        return
    cur.execute("SELECT seq, role, content, reasoning, tool_calls, tool_call_id, attachments, model, msg_id FROM conversation_turns WHERE session_id = %s ORDER BY seq", (row[0],))
    rows = cur.fetchall()
    con.close()
    for seq, role, content, reasoning, tool_calls, tcall_id, atts, model, msg_id in rows:
        if args.seq is not None and seq != args.seq:
            continue
        out = {"seq": seq, "role": role, "msg_id": msg_id}
        if content:
            out["content"] = content if len(content) <= 2000 else content[:2000] + "…"
        if reasoning:
            out["reasoning"] = reasoning[:800] + ("…" if len(reasoning) > 800 else "")
        if tool_calls:
            out["tool_calls"] = [{"id": t["id"][:12], "name": t["name"],
                                  "arguments": json.dumps(t.get("arguments"))[:300]}
                                 for t in json.loads(tool_calls)]
        if tcall_id:
            out["tool_call_id"] = tcall_id[:12]
        if atts and atts != "[]":
            out["attachments"] = json.loads(atts)
        if model:
            out["model"] = model
        print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    pi = sub.add_parser("import")
    pi.add_argument("path")
    pi.add_argument("--user", default="zakk")
    pl = sub.add_parser("list")
    ps = sub.add_parser("show")
    ps.add_argument("session_id")
    ps.add_argument("--seq", type=int, default=None)
    args = p.parse_args()
    {"import": cmd_import, "list": cmd_list, "show": cmd_show}[args.cmd](args)
