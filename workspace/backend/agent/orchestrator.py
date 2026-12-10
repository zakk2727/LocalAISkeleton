import os
import asyncio
import json
import time
import uuid
from typing import Any, Dict, List, Optional

import redis.asyncio as redis
from adapters.adapter import Adapter, LLAMA_SERVER_TOOL_NAMES
from core.database import db
from mcp_manager import MCPToolManager
from contextvars import ContextVar
from dotenv import load_dotenv

_active_orchestrator: ContextVar[Optional["SubAgentOrchestrator"]] = ContextVar("_active_orchestrator", default=None)

# Anchor to the canonical .env regardless of CWD (utils/ -> /ai-platform/).
_ENV_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
load_dotenv(_ENV_PATH)

_REDIS_PASS = os.getenv("REDIS_PASSWORD")
REDIS_URL = f"redis://:{_REDIS_PASS}@redis-cache:6379/0"

SUBAGENT_PROFILES = {
    "researcher": (
        "You are a focused Research Sub-Agent. Use SearXNG and Qdrant tools to gather verified facts. "
        "Save raw findings to /ai-platform/workspace/tmp/ when appropriate and return a concise summary."
    ),
    "coder": (
        "You are a Software Engineering Sub-Agent. Write clean, production-ready code inside /ai-platform. "
        "Verify syntax and tests before reporting completion."
    ),
    "analyst": (
        "You are a Log & Data Analyst Sub-Agent. Inspect bulky logs or datasets, identify root causes, "
        "and return only actionable bullet points."
    ),
}

ORCHESTRATOR_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "spawn_subagent",
            "description": "Spawn an asynchronous background sub-agent worker for research, coding, or log analysis.",
            "parameters": {
                "type": "object",
                "properties": {
                    "agent_role": {"type": "string", "enum": ["researcher", "coder", "analyst"]},
                    "objective": {"type": "string", "description": "Clear, self-contained task instructions."},
                    "allowed_tools": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["agent_role", "objective"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_subagent_status",
            "description": "Query live progress, status, and result summaries for sub-agents in this session.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "Optional task UUID. Omit to list all workers."}
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_subagent",
            "description": "Immediately cancel a running or queued background sub-agent worker.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "UUID of the sub-agent task to cancel."}
                },
                "required": ["task_id"],
            },
        },
    },
]

ROLE_RESTRICTED_TOOLS = {
    "search_wikipedia": {"researcher"},
}

def _parse_uuid(val: Optional[str]) -> Optional[uuid.UUID]:
    if not val:
        return None
    try:
        return uuid.UUID(str(val).strip())
    except (ValueError, AttributeError):
        return None

class SubAgentOrchestrator:
    def __init__(self, session, mcp_manager: MCPToolManager):
        self.session = session
        self.mcp = mcp_manager
        self.redis = redis.from_url(REDIS_URL, decode_responses=True)
        self.active_workers: Dict[str, asyncio.Task] = {}
        self._worker_meta: Dict[str, Dict[str, Any]] = {}
        
    def bind_context(self):
        """Bind this session's orchestrator to the current async task context."""
        return _active_orchestrator.set(self)
    
    @staticmethod
    def reset_context(token) -> None:
        """Restore the previous context state using the token from bind_context()."""
        if token is not None:
            _active_orchestrator.reset(token)
    
    @classmethod
    def register_with_mcp(cls, mcp_manager: MCPToolManager) -> None:
        """Register orchestrator tools once into the singleton MCPToolManager."""
        async def _dispatch(tool_name: str, raw_args: str) -> str:
            orch = _active_orchestrator.get()
            if orch is None:
                return json.dumps({"error": "No active SubAgentOrchestrator bound to this session."})

            args = json.loads(raw_args or "{}")
            if tool_name == "spawn_subagent":
                await orch.session.emit(
                    "status_update",
                    content=f"Spawning {args.get('agent_role', 'worker')} sub-agent...",
                )
                task_id = await orch.spawn(
                    agent_role=args.get("agent_role", "researcher"),
                    objective=args.get("objective", ""),
                    model_name=orch.session.active_draft.get("model") or "ARIA-27B-Multimodal",
                    allowed_tools=args.get("allowed_tools"),
                )
                return json.dumps({"task_id": task_id, "status": "running"})
            
            if tool_name == "check_subagent_status":
                raw_tid = args.get("task_id")
                if raw_tid and _parse_uuid(raw_tid) is None:
                    # Fallback: return all workers in this session if the model passed a role/label instead of a UUID
                    workers = await cls.get_session_workers(orch.session.session_id)
                    return json.dumps({
                        "warning": f"'{raw_tid}' is not a valid task UUID; listing all session workers instead.",
                        "workers": workers,
                    })
                workers = await cls.get_session_workers(
                    orch.session.session_id, task_id=raw_tid
                )
                return json.dumps({"workers": workers})

            if tool_name == "cancel_subagent":
                raw_tid = args.get("task_id", "")
                if _parse_uuid(raw_tid) is None:
                    return json.dumps({"error": f"Invalid task_id '{raw_tid}'. Pass the exact UUID returned by spawn_subagent."})
                ok = await orch.cancel_worker(raw_tid)
                return json.dumps({"task_id": raw_tid, "cancelled": ok})

            if tool_name == "check_subagent_status":
                workers = await cls.get_session_workers(
                    orch.session.session_id, task_id=args.get("task_id")
                )
                return json.dumps({"workers": workers})

            if tool_name == "cancel_subagent":
                ok = await orch.cancel_worker(args.get("task_id", ""))
                return json.dumps({"task_id": args.get("task_id"), "cancelled": ok})

            return json.dumps({"error": f"Unhandled orchestrator tool: {tool_name}"})

        for schema in ORCHESTRATOR_TOOLS:
            t_name = schema["function"]["name"]
            mcp_manager.register_virtual_tool(
                schema,
                lambda raw_args, name=t_name: _dispatch(name, raw_args),
            )
        
    @staticmethod
    async def get_task_events(task_id: str) -> List[Dict[str, Any]]:
        parsed = _parse_uuid(task_id)
        if parsed is None:
            return []

        rows = await db.fetch(
            """
            SELECT id,
                   task_id::text AS task_id,
                   step_num,
                   event_type,
                   COALESCE(tool_name, '') AS tool_name,
                   payload::text AS payload,
                   tokens_delta,
                   created_at::text AS created_at
            FROM public.agent_task_events
            WHERE task_id = $1
            ORDER BY id ASC
            """,
            parsed,
        )
        return [dict(r) for r in rows]

    @staticmethod
    async def ensure_schema() -> None:
        """Ensures the normalized agent_task_ledger table and indexes exist on startup."""
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS public.agent_task_ledger (
                id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                task_id uuid UNIQUE NOT NULL DEFAULT gen_random_uuid(),
                session_id text REFERENCES public.conversations(session_id) ON DELETE CASCADE,
                spawn_turn_id int REFERENCES public.conversation_turns(id) ON DELETE SET NULL,
                parent_task_id uuid REFERENCES public.agent_task_ledger(task_id) ON DELETE CASCADE,
                agent_role text NOT NULL DEFAULT 'general',
                model_name text NOT NULL DEFAULT 'ARIA-27B-Multimodal',
                objective text NOT NULL,
                status text NOT NULL DEFAULT 'queued',
                progress_pct int4 NOT NULL DEFAULT 0 CHECK (progress_pct BETWEEN 0 AND 100),
                current_step text DEFAULT '',
                active_tool text DEFAULT '',
                result_summary text DEFAULT '',
                artifact_path text DEFAULT '',
                tokens_used int NOT NULL DEFAULT 0,
                created_at timestamptz NOT NULL DEFAULT now(),
                updated_at timestamptz NOT NULL DEFAULT now(),
                completed_at timestamptz
            );
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_task_ledger_session_status
                ON public.agent_task_ledger(session_id, status);
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_task_ledger_parent_task
                ON public.agent_task_ledger(parent_task_id)
                WHERE parent_task_id IS NOT NULL;
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS public.agent_task_events (
                id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                task_id uuid NOT NULL REFERENCES public.agent_task_ledger(task_id) ON DELETE CASCADE,
                step_num int NOT NULL,
                event_type text NOT NULL,       -- 'reasoning', 'tool_call', 'tool_result', 'error'
                tool_name text,
                payload jsonb NOT NULL DEFAULT '{}'::jsonb,
                tokens_delta int DEFAULT 0,
                created_at timestamptz NOT NULL DEFAULT now());
            """
        )
        await db.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_task_events_task_step
                ON public.agent_task_events(task_id, step_num);
            """
                )

    async def _resolve_latest_spawn_turn_id(self) -> Optional[int]:
        """Finds the most recent assistant turn ID in conversation_turns to link spawn_turn_id."""
        row = await db.fetchrow(
            """
            SELECT id
            FROM public.conversation_turns
            WHERE session_id = $1 AND role = 'assistant'
            ORDER BY seq DESC, id DESC
            LIMIT 1
            """,
            self.session.session_id,
        )
        return int(row["id"]) if row else None

    async def spawn(
        self,
        agent_role: str,
        objective: str,
        model_name: str = "ARIA-27B-Multimodal",
        allowed_tools: Optional[List[str]] = None,
        parent_task_id: Optional[str] = None,
        spawn_turn_id: Optional[int] = None,
    ) -> str:
        task_id = str(uuid.uuid4())
        started_at_monotonic = time.monotonic()

        if spawn_turn_id is None:
            spawn_turn_id = await self._resolve_latest_spawn_turn_id()

        parent_uuid = uuid.UUID(parent_task_id) if parent_task_id else None

        await db.execute(
            """
            INSERT INTO public.agent_task_ledger (
                task_id, session_id, spawn_turn_id, parent_task_id,
                agent_role, model_name, objective, status,
                progress_pct, current_step, active_tool
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, 'running', 5, 'Initializing worker...', '')
            """,
            uuid.UUID(task_id),
            self.session.session_id,
            spawn_turn_id,
            parent_uuid,
            agent_role,
            model_name,
            objective,
        )

        self._worker_meta[task_id] = {
            "agent_role": agent_role,
            "model_name": model_name,
            "parent_task_id": parent_task_id,
            "objective": objective,
            "started_monotonic": started_at_monotonic,
            "tokens_used": 0,
        }

        await self._broadcast_state(
            task_id=task_id,
            status="running",
            progress_pct=5,
            current_step="Initializing worker...",
        )
        
        worker_task = self.session.spawn_background_task(
            self._run_worker(
                task_id=task_id,
                agent_role=agent_role,
                objective=objective,
                model_name=model_name,
                allowed_tools=allowed_tools,
            ),
            label=f"{agent_role}:{task_id[:8]}",
        )
        self.active_workers[task_id] = worker_task
        return task_id

    async def cancel_worker(self, task_id: str) -> bool:
        parsed = _parse_uuid(task_id)
        if parsed is None:
            return False

        task = self.active_workers.pop(task_id, None)
        if task and not task.done():
            task.cancel()

        await db.execute(
            """
            UPDATE public.agent_task_ledger
            SET status = 'cancelled',
                current_step = 'Cancelled by user/ARIA',
                active_tool = '',
                updated_at = NOW(),
                completed_at = NOW()
            WHERE task_id = $1 AND status IN ('queued', 'running')
            """,
            parsed,
        )

        await self._broadcast_state(
            task_id=task_id,
            status="cancelled",
            progress_pct=0,
            current_step="Cancelled by user/ARIA",
        )
        self._worker_meta.pop(task_id, None)
        return True

    async def cancel_all(self) -> None:
        for tid in list(self.active_workers.keys()):
            await self.cancel_worker(tid)

    async def _record_step_event(
        self, task_id: str, step_num: int, event_type: str, tool_name: str = "", payload: Optional[Dict[str, Any]] = None
    ) -> None:
        """Best-effort insert into agent_task_events if the optional 3NF audit table exists."""
        try:
            await db.execute(
                """
                INSERT INTO public.agent_task_events (task_id, step_num, event_type, tool_name, payload)
                VALUES ($1, $2, $3, $4, $5)
                """,
                uuid.UUID(task_id),
                step_num,
                event_type,
                tool_name or None,
                payload or {},
            )
        except Exception:
            # Ignore if optional agent_task_events table has not been migrated
            pass

    async def _broadcast_state(
        self,
        task_id: str,
        status: str,
        progress_pct: int,
        current_step: str,
        active_tool: str = "",
        result_summary: str = "",
        artifact_path: str = "",
    ) -> None:
        meta = self._worker_meta.get(task_id, {})
        started = meta.get("started_monotonic")
        elapsed_ms = int((time.monotonic() - started) * 1000) if started else 0

        payload = {
            "timestamp_ms": int(time.time() * 1000),
            "session_id": self.session.session_id,
            "task_id": task_id,
            "parent_task_id": meta.get("parent_task_id") or "",
            "agent_role": meta.get("agent_role", "general"),
            "model_name": meta.get("model_name", "ARIA-27B-Multimodal"),
            "status": status,
            "progress_pct": progress_pct,
            "current_step": current_step,
            "active_tool": active_tool,
            "objective": meta.get("objective", ""),
            "result_summary": result_summary,
            "artifact_path": artifact_path,
            "tokens_used": meta.get("tokens_used", 0),
            "elapsed_ms": elapsed_ms,
        }

        await self.session.emit("subagent_update", **payload)
        try:
            await self.redis.publish(
                f"aria:agent_events:{self.session.session_id}",
                json.dumps({"type": "subagent_update", **payload}),
            )
        except Exception:
            pass

    async def _run_worker(
        self,
        task_id: str,
        agent_role: str,
        objective: str,
        model_name: str,
        allowed_tools: Optional[List[str]],
    ) -> str:
        task_uuid = uuid.UUID(task_id)
        sys_prompt = SUBAGENT_PROFILES.get(agent_role, SUBAGENT_PROFILES["researcher"])
        history: List[Dict[str, Any]] = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": objective},
        ]
        
        blocked = {"spawn_subagent", "check_subagent_status", "cancel_subagent", "ask_clarification"}
        tools = [
            t
            for t in self.mcp.openai_tools
            if t["function"]["name"] not in blocked
            and (
                t["function"]["name"] not in ROLE_RESTRICTED_TOOLS
                or agent_role in ROLE_RESTRICTED_TOOLS[t["function"]["name"]]
            )
            and (not allowed_tools or t["function"]["name"] in allowed_tools)
        ]

        max_steps = 100
        tokens_est = max(1, (len(sys_prompt) + len(objective)) // 4)

        try:
            for step_num in range(1, max_steps + 1):
                progress = min(90, int((step_num / max_steps) * 85) + 10)
                step_label = f"Reasoning pass {step_num}/{max_steps}"

                await db.execute(
                    """
                    UPDATE public.agent_task_ledger
                    SET progress_pct = $2,
                        current_step = $3,
                        active_tool = '',
                        tokens_used = $4,
                        updated_at = NOW()
                    WHERE task_id = $1
                    """,
                    task_uuid,
                    progress,
                    step_label,
                    tokens_est,
                )
                await self._broadcast_state(task_id, "running", progress, step_label)
                
                assistant_chunks: List[str] = []
                reasoning_chunks: List[str] = []
                tool_calls: List[Dict[str, Any]] = []

                async for event in Adapter.call_llm_events(model_name, history, tools=tools):
                    if event["type"] == "content":
                        assistant_chunks.append(event["chunk"])
                    elif event["type"] == "reasoning":
                        reasoning_chunks.append(event["chunk"])
                    elif event["type"] == "tool_call":
                        tool_calls.append(event["tool_call"])

                reply = "".join(assistant_chunks).strip()
                reasoning_text = "".join(reasoning_chunks).strip()
                tokens_est += max(1, (len(reply) + len(reasoning_text)) // 4)
                if task_id in self._worker_meta:
                    self._worker_meta[task_id]["tokens_used"] = tokens_est

                if not tool_calls:
                    if not reply and step_num < max_steps:
                        history.append({
                            "role": "user",
                            "content": "Provide a clear, concise final summary of your findings now (no tool calls).",
                        })
                        continue

                    final_summary = reply or reasoning_text or "(Sub-agent completed with no text output.)"
                    await db.execute(
                        """
                        UPDATE public.agent_task_ledger
                        SET status = 'completed',
                            progress_pct = 100,
                            current_step = 'Completed',
                            active_tool = '',
                            result_summary = $2,
                            tokens_used = $3,
                            updated_at = NOW(),
                            completed_at = NOW()
                        WHERE task_id = $1
                        """,
                        task_uuid,
                        final_summary,
                        tokens_est,
                    )
                    await self._record_step_event(
                        task_id, step_num, "completion", payload={"summary": final_summary[:1000]}
                    )
                    await self._broadcast_state(
                        task_id=task_id,
                        status="completed",
                        progress_pct=100,
                        current_step="Completed",
                        result_summary=final_summary,
                    )
                    return final_summary

                formatted_tcs = [
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {"name": tc["name"], "arguments": tc["arguments"]},
                    }
                    for tc in tool_calls
                ]
                history.append({"role": "assistant", "content": reply or None, "tool_calls": formatted_tcs})

                for tc in tool_calls:
                    tool_name = tc["name"]
                    tool_label = f"Executing {tool_name}"

                    await db.execute(
                        """
                        UPDATE public.agent_task_ledger
                        SET progress_pct = $2,
                            current_step = $3,
                            active_tool = $4,
                            tokens_used = $5,
                            updated_at = NOW()
                        WHERE task_id = $1
                        """,
                        task_uuid,
                        progress,
                        tool_label,
                        tool_name,
                        tokens_est,
                    )
                    await self._broadcast_state(
                        task_id=task_id,
                        status="running",
                        progress_pct=progress,
                        current_step=tool_label,
                        active_tool=tool_name,
                    )
                    await self._record_step_event(task_id, step_num, "tool_call", tool_name=tool_name, payload={"arguments": tc["arguments"]})

                    if self.mcp.is_known_tool(tool_name):
                        res = await self.mcp.execute_tool(tool_name, tc["arguments"])
                    elif tool_name in LLAMA_SERVER_TOOL_NAMES:
                        res = await Adapter.execute_llama_server_tool(model_name, tool_name, tc["arguments"], cwd="/ai-platform")
                    else:
                        res = json.dumps({"error": f"Unknown tool '{tool_name}'"})

                    if len(res) > 12000:
                        res = res[:12000] + "\n...[TRUNCATED]..."

                    tokens_est += max(1, len(res) // 4)
                    if task_id in self._worker_meta:
                        self._worker_meta[task_id]["tokens_used"] = tokens_est

                    await self._record_step_event(
                        task_id, step_num, "tool_result", tool_name=tool_name, payload={"preview": res[:1000]}
                    )
                    history.append({"role": "tool", "tool_call_id": tc["id"], "content": res})

            raise RuntimeError(f"Sub-agent exceeded maximum step budget ({max_steps}).")

        except asyncio.CancelledError:
            await db.execute(
                """
                UPDATE public.agent_task_ledger
                SET status = 'cancelled',
                    current_step = 'Cancelled',
                    active_tool = '',
                    updated_at = NOW(),
                    completed_at = COALESCE(completed_at, NOW())
                WHERE task_id = $1
                """,
                task_uuid,
            )
            raise
        except Exception as exc:
            err_msg = str(exc)[:500]
            await db.execute(
                """
                UPDATE public.agent_task_ledger
                SET status = 'failed',
                    current_step = $2,
                    active_tool = '',
                    tokens_used = $3,
                    updated_at = NOW(),
                    completed_at = NOW()
                WHERE task_id = $1
                """,
                task_uuid,
                f"Error: {err_msg}",
                tokens_est,
            )
            await self._record_step_event(task_id, max_steps, "error", payload={"error": err_msg})
            await self._broadcast_state(
                task_id=task_id,
                status="failed",
                progress_pct=0,
                current_step=f"Error: {err_msg}",
            )
            raise
        finally:
            self.active_workers.pop(task_id, None)
            self._worker_meta.pop(task_id, None)

    @staticmethod
    async def get_session_workers(session_id: str, task_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Fetches normalized worker rows formatted for GET /sessions/{session_id}/agents and check_subagent_status."""
        parsed_tid = _parse_uuid(task_id)
        if parsed_tid:
            rows = await db.fetch(
                """
                SELECT
                    task_id::text AS task_id,
                    parent_task_id::text AS parent_task_id,
                    spawn_turn_id,
                    agent_role,
                    model_name,
                    status,
                    progress_pct,
                    COALESCE(current_step, '') AS current_step,
                    COALESCE(active_tool, '') AS active_tool,
                    objective,
                    COALESCE(result_summary, '') AS result_summary,
                    COALESCE(artifact_path, '') AS artifact_path,
                    tokens_used,
                    EXTRACT(EPOCH FROM (COALESCE(completed_at, NOW()) - created_at)) * 1000 AS elapsed_ms
                FROM public.agent_task_ledger
                WHERE session_id = $1 AND task_id = $2
                ORDER BY id ASC
                """,
                session_id,
                parsed_tid,
            )
        else:
            rows = await db.fetch(
                """
                SELECT
                    task_id::text AS task_id,
                    parent_task_id::text AS parent_task_id,
                    spawn_turn_id,
                    agent_role,
                    model_name,
                    status,
                    progress_pct,
                    COALESCE(current_step, '') AS current_step,
                    COALESCE(active_tool, '') AS active_tool,
                    objective,
                    COALESCE(result_summary, '') AS result_summary,
                    COALESCE(artifact_path, '') AS artifact_path,
                    tokens_used,
                    EXTRACT(EPOCH FROM (COALESCE(completed_at, NOW()) - created_at)) * 1000 AS elapsed_ms
                FROM public.agent_task_ledger
                WHERE session_id = $1
                ORDER BY id ASC
                """,
                session_id,
            )

        workers = []
        for r in rows:
            item = dict(r)
            item["elapsed_ms"] = int(item["elapsed_ms"] or 0)
            workers.append(item)
        return workers
