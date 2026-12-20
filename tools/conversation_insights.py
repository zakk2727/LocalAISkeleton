#!/usr/bin/env python3
"""conversation_insights.py — extract durable user facts from archived
conversations into the user_preferences store (Qdrant + PG) via memory_store
add semantics.

Model: ARIA-27B-Multimodal (reasoning model: max_tokens >= 1500 with an
explicit reasoning budget). Dedup: candidate embedded, skipped when the best
cosine in the collection > 0.92. Stability: stable = user-explicit;
transient = inferred / tool-observed.

Subcommands:
  extract [--session S] [--user U] [--no-refresh] [--dry-run]
  e2e [--session S]

Ops: per-session failure isolation, agent_task_ledger entry per run,
checkpoint update per run, log -> /ai-platform/logs/conversation_insights.log.
"""
import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import memory_store as ms

CFG = {
    "llm_model": "ARIA-27B-Multimodal",
    "max_tokens": 2000,
    "chunk_chars": 12000,
    "dedup_threshold": 0.92,
    "max_facts_per_session": 10,
    "log_file": "/ai-platform/logs/conversation_insights.log",
    "checkpoint": "/ai-platform/workspace/_checkpoint.json",
}

MS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "memory_store.py")

EXTRACT_SYS = """You are ARIA's conversation-insight extractor. You read archived turns of a conversation between the user (Zakk) and ARIA, and you extract durable, user-scoped facts worth persisting across sessions.

WHAT COUNTS (one atomic fact per item, self-contained, <= 30 words, present tense):
- User-stated preferences, conventions, corrections, decisions, confirmations ("I prefer X", "always use Y", "stop doing Z").
- Durable facts about the user's environment, stack, projects, people, pets, hardware.
- Facts directly observed via tool results that describe the user's environment (label these transient).
SKIP: one-off task chatter, ARIA-internal trivia, anything not about the user or the user's environment.

STABILITY (required):
- "stable": the user explicitly stated, chose, corrected, or confirmed it.
- "transient": you inferred it, or it was only observed via tool results / assistant behavior.
CONFIDENCE (0.00-1.00): user-explicit >= 0.9; tool-observed 0.60-0.85; inferred 0.50-0.80.

EVIDENCE: a verbatim quote from the transcript that supports the fact (<= 200 chars). It must be an exact substring of the transcript you were given — no paraphrase, no completion of truncated text.
TURNS: "turn_seq_start" / "turn_seq_end" are the [seq N] numbers where the evidence appears (equal for a single turn).

ANTI-HALLUCINATION:
- Every fact must be traceable to its evidence quote. If you cannot quote it exactly, drop the fact.
- Never invent names, versions, dates, numbers, or outcomes that are not present in the transcript.
- When the user changes or supersedes an earlier statement, emit only the current state, worded as today's truth (no "used to" phrasing).
- One fact per distinct idea; do not emit near-duplicate variants.
- Any secret-looking value appears as [REDACTED]; keep it exactly as [REDACTED], never reconstruct a value.

OUTPUT (strict JSON, no markdown, no commentary):
{"facts": [{"text": "...", "stability": "stable"|"transient", "confidence": 0.0, "evidence": "...", "turn_seq_start": 0, "turn_seq_end": 0}]}
At most 10 facts per transcript. If nothing qualifies, output {"facts": []}."""

def log(msg):
    line = f"{datetime.now(timezone.utc).isoformat()} {msg}"
    print(line)
    try:
        os.makedirs(os.path.dirname(CFG["log_file"]), exist_ok=True)
        with open(CFG["log_file"], "a") as f:
            f.write(line + "\n")
    except OSError:
        pass

def ledger_start(task, notes="", session_id=None):
    with ms.pg_session() as cur:
        cur.execute(
            """INSERT INTO agent_task_ledger
               (session_id, agent_role, objective, status, current_step, progress_pct, result_summary)
               VALUES (%s::uuid, %s, %s, 'running', %s, 0, %s)
               RETURNING task_id""",
            (session_id, "summarizer", task, notes or task, notes),
        )
        return str(cur.fetchone()[0])

def ledger_update(lid, status, notes):
    is_done = status in ("done", "completed", "failed", "cancelled", "pass", "fail")
    pct = 100 if status in ("done", "completed", "pass") else 0
    with ms.pg_session() as cur:
        cur.execute(
            """UPDATE agent_task_ledger
               SET status=%s,
                   current_step=%s,
                   progress_pct=%s,
                   result_summary=%s,
                   updated_at=now(),
                   completed_at=CASE WHEN %s THEN now() ELSE completed_at END
               WHERE task_id=%s::uuid""",
            (status, notes, pct, notes, is_done, lid),
        )

def update_checkpoint(summary):
    path = CFG["checkpoint"]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        with open(path) as f:
            cp = json.load(f)
    except (OSError, ValueError):
        cp = {}
    cp["last_updated"] = datetime.now(timezone.utc).isoformat()
    cp["extraction_result"] = summary
    if summary.get("last_action"):
        cp["last_action"] = summary["last_action"]
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cp, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


# ---------- transcript ----------

def list_sessions(only_unextracted: bool = True, min_turns: int = 2):
    with ms.pg_session() as cur:
        if only_unextracted:
            cur.execute(
                """SELECT c.session_id, c.name, c.user_id, c.started_at
                   FROM conversations c
                   WHERE NOT EXISTS (
                       SELECT 1 FROM user_preferences up
                       WHERE up.conversation_id = c.session_id
                         AND up.source = 'conversation_insights'
                   )
                   AND NOT EXISTS (
                       SELECT 1 FROM agent_task_ledger atl
                       WHERE atl.session_id = c.session_id
                         AND atl.objective = 'conversation_insights.session'
                         AND atl.status = 'done'
                   )
                   AND (
                       SELECT COUNT(*) FROM conversation_turns ct
                       WHERE ct.session_id = c.session_id
                         AND ct.role IN ('user', 'assistant')
                         AND COALESCE(TRIM(ct.content), '') != ''
                   ) >= %s
                   ORDER BY c.started_at""",
                (min_turns,),
            )
        else:
            cur.execute(
                """SELECT c.session_id, c.name, c.user_id, c.started_at
                   FROM conversations c
                   WHERE (
                       SELECT COUNT(*) FROM conversation_turns ct
                       WHERE ct.session_id = c.session_id
                         AND ct.role IN ('user', 'assistant')
                         AND COALESCE(TRIM(ct.content), '') != ''
                   ) >= %s
                   ORDER BY c.started_at""",
                (min_turns,),
            )
        return cur.fetchall()

def resolve_session(prefix):
    with ms.pg_session() as cur:
        cur.execute(
            "SELECT session_id FROM conversations WHERE session_id = %s OR session_id LIKE %s",
            (prefix, prefix + "%"),
        )
        row = cur.fetchone()
        return row[0] if row else None


def _jloads(v):
    if isinstance(v, (dict, list)):
        return v
    try:
        return json.loads(v)
    except (ValueError, TypeError):
        return None


def build_transcript(session_id):
    """Return (meta, [(seq_min, seq_max, chunk_text), ...])."""
    with ms.pg_session() as cur:
        cur.execute(
            "SELECT session_id FROM conversations WHERE session_id = %s OR session_id LIKE %s",
            (session_id, session_id + "%"),
        )
        srow = cur.fetchone()
        if not srow:
            return None, []
        session_id = srow[0]
        cur.execute("SELECT name, started_at FROM conversations WHERE session_id=%s", (session_id,))
        mrow = cur.fetchone()
        cur.execute(
            """SELECT seq, role, content, tool_calls, tool_call_id, attachments
               FROM conversation_turns WHERE session_id=%s ORDER BY seq""",
            (session_id,),
        )
        rows = cur.fetchall()

    meta = {
        "name": (mrow[0] if mrow else "?"),
        "started_at": str(mrow[1]) if mrow and mrow[1] else "?",
    }
    segs = []
    for seq, role, content, tool_calls, tcall_id, atts in rows:
        if role == "system":
            continue
        c = (content or "").strip()
        if role == "tool":
            c = c[:250] + ("…" if len(c) > 250 else "")
            line = f"[seq {seq} | tool_result] {c}" if c else f"[seq {seq} | tool_result (empty)]"
        else:
            if len(c) > 800:
                c = c[:800] + "…"
            line = f"[seq {seq} | {role}] {c}" if c else f"[seq {seq} | {role}] (empty)"
        tcs = _jloads(tool_calls)
        if tcs:
            for tc in tcs:
                a = tc.get("arguments")
                if isinstance(a, (dict, list)):
                    a = json.dumps(a, ensure_ascii=False)
                line += f" => tool_call {tc.get('name')}({str(a)[:150]})"
        atts_list = _jloads(atts)
        if atts_list:
            for a in atts_list:
                line += f" (attachment: {a.get('type')} {a.get('name')} {a.get('size')}B)"
        segs.append((seq, line))

    chunks, cur_chunk, cur_len, cur_min, cur_max = [], [], 0, None, None
    for seq, line in segs:
        if cur_chunk and cur_len + len(line) > CFG["chunk_chars"]:
            chunks.append((cur_min, cur_max, "\n".join(cur_chunk)))
            cur_chunk, cur_len = [], 0
        if cur_min is None:
            cur_min = seq
        cur_max = seq
        cur_chunk.append(line)
        cur_len += len(line) + 1
    if cur_chunk:
        chunks.append((cur_min, cur_max, "\n".join(cur_chunk)))
    return meta, chunks


# ---------- LLM extraction ----------

async def llm_extract(session_id, meta, idx, n_chunks, smin, smax, transcript):
    user = (
        f"Session: {meta['name']} (started {meta['started_at']}; session {session_id[:8]})\n"
        f"Chunk {idx}/{n_chunks} of the transcript (turns seq {smin}..{smax}):\n\n"
        f"{transcript}\n\n"
        "Extract now. Keep internal reasoning under 250 tokens, then output the JSON object only."
    )
    return await ms.http_json(
        ms.CFG["llm_url"],
        {
            "model": CFG["llm_model"],
            "messages": [
                {"role": "system", "content": EXTRACT_SYS},
                {"role": "user", "content": user},
            ],
            "temperature": 0.1,
            "max_tokens": CFG["max_tokens"],
        },
    )


def parse_facts(resp):
    msg = (resp.get("choices") or [{}])[0].get("message") or {}
    for field in ("content", "reasoning_content"):
        t = (msg.get(field) or "").strip()
        if not t:
            continue
        if t.startswith("```"):
            t = t.strip("`")
            if t.startswith("json"):
                t = t[4:]
        obj = None
        try:
            obj = json.loads(t)
        except ValueError:
            i, j = t.find("{"), t.rfind("}")
            if i != -1 and j > i:
                try:
                    obj = json.loads(t[i : j + 1])
                except ValueError:
                    obj = None
        if isinstance(obj, dict) and isinstance(obj.get("facts"), list):
            return obj["facts"]
    return []


def validate_fact(f, smin, smax):
    if not isinstance(f, dict):
        return None
    text = str(f.get("text") or "").strip()
    if not (10 <= len(text) <= 240):
        return None
    stab = f.get("stability")
    if stab not in ("stable", "transient"):
        stab = "transient"
    try:
        conf = max(0.0, min(1.0, float(f.get("confidence"))))
    except (ValueError, TypeError):
        conf = 0.6
    ev = str(f.get("evidence") or "").strip()
    if not ev:
        return None
    if len(ev) > 300:
        ev = ev[:300]

    def seqnum(v):
        try:
            v = int(v)
        except (ValueError, TypeError):
            return None
        return max(smin, min(smax, v))

    s1 = seqnum(f.get("turn_seq_start"))
    if s1 is None:
        return None
    s2 = seqnum(f.get("turn_seq_end"))
    if s2 is None:
        s2 = s1
    if s2 < s1:
        s1, s2 = s2, s1
    return {
        "text": text,
        "stability": stab,
        "confidence": conf,
        "evidence": ev,
        "turn_seq_start": s1,
        "turn_seq_end": s2,
    }

# ---------- per-session extraction ----------

async def extract_session(session_id, user, no_refresh, dry_run):
    meta, chunks = build_transcript(session_id)
    if not chunks:
        return {
            "session": session_id[:8],
            "error": "no transcript",
            "stored": 0,
            "skipped": 0,
            "candidates": [],
        }

    candidates = []
    for idx, (smin, smax, transcript) in enumerate(chunks):
        chunk_facts = []
        for attempt in range(2):
            resp = await llm_extract(session_id, meta, idx + 1, len(chunks), smin, smax, transcript)
            chunk_facts = [
                v for f in parse_facts(resp) if (v := validate_fact(f, smin, smax))
            ]
            if chunk_facts:
                break
        candidates.extend(chunk_facts)

    seen, uniq = set(), []
    for f in candidates:
        k = f["text"].strip().lower()
        if k and k not in seen:
            seen.add(k)
            uniq.append(f)

    if len(uniq) > CFG["max_facts_per_session"]:
        uniq.sort(key=lambda x: (x["stability"] != "stable", -x["confidence"]))
        uniq = uniq[: CFG["max_facts_per_session"]]

    stored, skipped = [], []
    for f in uniq:
        if dry_run:
            skipped.append({"text": f["text"], "score": None})
            continue
        r = await ms.async_add(
            text=f["text"],
            user=user,
            source="conversation_insights",
            no_refresh=no_refresh,
            stability=f["stability"],
            confidence=round(f["confidence"], 2),
            evidence=f["evidence"],
            conv_id=session_id,
            seq_start=f["turn_seq_start"],
            seq_end=f["turn_seq_end"],
            dedup=True,
            dedup_threshold=CFG["dedup_threshold"],
        )
        if r["status"] == "dedup_skip":
            skipped.append({"text": f["text"], "score": r["score"]})
        else:
            stored.append(f)

    return {
        "session": session_id[:8],
        "chunks": len(chunks),
        "candidates": len(uniq),
        "stored": stored,
        "skipped": skipped,
        "dry_run": dry_run,
    }


async def cmd_extract(args):
    sessions = list_sessions(only_unextracted=not bool(args.session))
    if args.session:
        full = resolve_session(args.session)
        if not full:
            print(json.dumps({"error": f"no session matching {args.session}"}))
            return
        sessions = [s for s in sessions if s[0] == full]
        if not sessions:
            print(json.dumps({"error": f"no session matching {args.session}"}))
            return

    task = "conversation_insights.extract"
    lid = ledger_start(task, f"sessions={len(sessions)} dry_run={args.dry_run}")
    results, errors = [], []
    total_stored = total_skipped = total_cand = 0

    for sid, name, uid, started in sessions:
        user = args.user or uid or "zakk"
        try:
            r = await extract_session(sid, user, args.no_refresh, args.dry_run)
            results.append(r)
            total_stored += len(r["stored"])
            total_skipped += len(r["skipped"])
            total_cand += r["candidates"]
            if not args.dry_run and not r.get("error"):
                s_lid = ledger_start(
                    "conversation_insights.session",
                    f"candidates={r['candidates']} stored={len(r['stored'])}",
                    session_id=sid,
                )
                ledger_update(
                    s_lid,
                    "done",
                    f"candidates={r['candidates']} stored={len(r['stored'])} skips={len(r['skipped'])}",
                )
            log(
                f"extract {sid[:8]}: candidates={r['candidates']} stored={len(r['stored'])} "
                f"dedup_skips={len(r['skipped'])} chunks={r['chunks']}"
            )
        except Exception as e:
            results.append({"session": sid[:8], "error": f"{type(e).__name__}: {e}"})
            errors.append(f"{sid[:8]}: {type(e).__name__}: {e}")
            log(f"extract {sid[:8]}: ERROR {type(e).__name__}: {e}")

    status = "done" if not errors else "partial"
    summary = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "dry_run": args.dry_run,
        "sessions_total": len(sessions),
        "sessions_ok": len(sessions) - len(errors),
        "candidates": total_cand,
        "facts_stored": total_stored,
        "dedup_skips": total_skipped,
        "errors": errors,
        "no_refresh": args.no_refresh,
        "last_action": None,
    }
    ledger_update(
        lid,
        status,
        f"candidates={total_cand} stored={total_stored} skips={total_skipped} errors={len(errors)}",
    )
    update_checkpoint(summary)
    print(json.dumps({"status": status, "results": results, **summary}, ensure_ascii=False, default=str))


async def cmd_e2e(args):
    sid = resolve_session(args.session)
    if not sid:
        print(json.dumps({"status": "fail", "error": f"no session {args.session}"}))
        return 1

    ledger_id = ledger_start("conversation_insights.e2e", f"session={sid[:8]}")
    out = {"session": sid[:8], "checks": {}}

    try:
        run1 = await extract_session(sid, "zakk", True, False)
        facts1 = run1["stored"]
        out["checks"]["run1_stored_ge_1"] = len(facts1) >= 1
        out["run1_stored"] = [f["text"] for f in facts1]

        with ms.pg_session() as cur:
            cur.execute(
                "SELECT content, stability, confidence, conversation_id, evidence "
                "FROM user_preferences WHERE conversation_id=%s AND source='conversation_insights'",
                (sid,),
            )
            rows = cur.fetchall()

        ok_rows = len(rows) >= len(facts1) and all(
            r[1] in ("stable", "transient") and r[2] is not None and r[3] == sid and r[4]
            for r in rows
        )
        out["checks"]["pg_rows_linked_with_stability_confidence_evidence"] = ok_rows

        recall_ok = True
        for f in facts1[:2]:
            data = await ms.async_recall(f["text"], user="zakk", top_k=3)
            texts = [r["text"] for r in data["results"]]
            recall_ok = (
                recall_ok
                and f["text"] in texts[:2]
                and all("stability" in r and "confidence" in r for r in data["results"])
            )
        out["checks"]["recall_returns_fact_top2_with_stability_confidence"] = recall_ok

        run2 = await extract_session(sid, "zakk", True, False)
        leaked = []
        fact1_texts = {x["text"] for x in facts1}
        for f in run2["stored"]:
            vec = (await ms.embed(f["text"]))[0]
            hits = await ms.q_search(vec, limit=5, user_id="zakk", kind="observation")
            for h in hits:
                if (
                    h["payload"].get("text") in fact1_texts
                    and h["score"] > CFG["dedup_threshold"]
                ):
                    leaked.append(f["text"])
                    break

        out["run2_stored"] = len(run2["stored"])
        out["run2_dedup_skips"] = len(run2["skipped"])
        out["leaked_duplicates"] = leaked
        out["checks"]["no_duplicate_leak_on_rerun"] = not leaked
        out["checks"]["rerun_dedup_skips"] = len(run2["skipped"]) >= 1 or not run2["stored"]

        ok = all(out["checks"].values())
        out["status"] = "pass" if ok and out["checks"]["run1_stored_ge_1"] else "fail"
        ledger_update(
            ledger_id,
            out["status"],
            f"stored={len(facts1)} skips={len(run2['skipped'])} leaked={len(leaked)}",
        )
    except Exception as e:
        out["status"] = "fail"
        out["error"] = f"{type(e).__name__}: {e}"
        ledger_update(ledger_id, "failed", out["error"])

    update_checkpoint(
        {
            "ts": datetime.now(timezone.utc).isoformat(),
            "extraction_result": {"mode": "e2e", "session": sid[:8], "status": out["status"]},
        }
    )
    print(json.dumps(out, ensure_ascii=False, default=str))
    return 0 if out["status"] == "pass" else 1


async def _async_main(args):
    try:
        if args.cmd == "extract":
            await cmd_extract(args)
            return 0
        elif args.cmd == "e2e":
            return await cmd_e2e(args)
    finally:
        if getattr(ms, "_HTTP_CLIENT", None) and not ms._HTTP_CLIENT.is_closed:
            await ms._HTTP_CLIENT.aclose()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("extract")
    p.add_argument("--session", default=None)
    p.add_argument("--user", default=None)
    p.add_argument("--no-refresh", action="store_true")
    p.add_argument("--dry-run", action="store_true")

    p = sub.add_parser("e2e")
    p.add_argument("--session", default="608e1b0d")

    args = ap.parse_args()
    sys.exit(asyncio.run(_async_main(args)))


if __name__ == "__main__":
    main()
