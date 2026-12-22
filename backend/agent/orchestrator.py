import asyncio
import json
import os
import time
import uuid
from contextvars import ContextVar
from typing import Any, Dict, List, Optional

import redis.asyncio as redis
from adapters.adapter import Adapter
from core.database import db
from dotenv import load_dotenv
from mcp_manager import MCPToolManager
from trading.robinhood_sim import RobinhoodSimService
from file_sync_router import ToolCallFileStreamer, set_file_generating


_active_orchestrator: ContextVar[Optional["SubAgentOrchestrator"]] = ContextVar("_active_orchestrator", default=None)
_active_worker_ctx: ContextVar[Optional[Dict[str, str]]] = ContextVar("_active_worker_ctx", default=None)

_ENV_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
load_dotenv(_ENV_PATH)

_REDIS_PASS = os.getenv("REDIS_PASSWORD")
REDIS_URL = f"redis://:{_REDIS_PASS}@redis-cache:6379/0"

SUBAGENT_PROFILES: Dict[str, str] = {
    "researcher": (
        "You are a focused Research Sub-Agent. Use SearXNG, Qdrant, notes, wikipedia, and read_agent_bus to gather verified facts. "
        "Broadcast key discoveries via publish_agent_message and return a concise summary."
    ),
    "coder": (
        "You are a Software Engineering Sub-Agent. Check read_agent_bus for sibling findings, write clean code "
        "inside /ai-platform, verify syntax/tests, and publish artifacts via publish_agent_message."
    ),
    "analyst": (
        "You are a Log & Data Analyst Sub-Agent. Inspect bulky logs or datasets, share root-cause findings via "
        "publish_agent_message, and return only actionable bullet points."
    ),
    "quant": (
            "You are a Quantitative Trading & Market Research Specialist operating in ARIA's sandbox.\n"
            "DATA GATEWAY RULES:\n"
            "- Heavy Robinhood GET tools automatically persist raw data into Postgres and Qdrant and return compact receipts.\n"
            "- Query historical OHLCV + SMA-20 via `pg_query` on `public.v_equity_bars_clean` or `sim_get_stored_historicals`.\n"
            "- Query cached option chains, scans, fundamentals, or field-level changes via `rh_query_slice`.\n"
            "- Query SEC filings via `kb_search(query=..., domain='sec_filings', sub_domain=SYMBOL)`.\n"
            "- Use `discover_tools` only when you need additional Robinhood endpoints not already mounted.\n"
            "- Always pass your `agent_id` and clear `rationale` when placing simulated trades via `sim_place_order`."
    ),
}

QUANT_STARTER_TOOLS = [
    "get_equity_quotes",
    "get_equity_historicals",
    "get_equity_technical_indicators",
    "sim_get_account",
    "sim_place_order",
    "rh_query_slice",
]

SUBAGENT_ROLE_EFFORT: Dict[str, str] = {
    "researcher": "medium",
    "analyst": "medium",
    "coder": "xhigh",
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
                    "agent_role": {"type": "string", "enum": ["researcher", "coder", "analyst", "quant"], "description": "Specialized role profile for the sub-agent.",},
                    "objective": {"type": "string", "description": "Clear, self-contained task instructions."},
                    "allowed_tools": {"type": "array", "items": {"type": "string"}},
                    "reasoning_effort": {
                        "type": "string",
                        "enum": ["none", "low", "medium", "high", "xhigh"],
                        "description": "Optional reasoning depth override (defaults: researcher=medium, analyst=high, coder=xhigh).",
                    },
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

WORKER_BUS_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "publish_agent_message",
            "description": "Send a discovery, artifact path, or handoff note over the session Redis bus to sibling agents and ARIA.",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_role": {"type": "string", "description": "Target role ('aria', 'researcher', 'coder', 'analyst', or 'all')."},
                    "topic": {"type": "string", "description": "Short topic tag for this message."},
                    "message": {"type": "string", "description": "Structured finding or instruction."},
                },
                "required": ["target_role", "topic", "message"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_agent_bus",
            "description": "Read recent messages and discoveries posted by sibling sub-agents on this session's Redis stream.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "Max recent entries to read (default 15)."}
                },
            },
        },
    },
]

ROLE_RESTRICTED_TOOLS = {
    "search_wikipedia": {"researcher"},
    "extract_wikipedia_tables": {"researcher"},
    "wiki_ingest_article": {"researcher"},
    "web_search": {"researcher"},
    "web_fetch_url": {"researcher"},
    "dump_to_tmp": {"researcher"},
    "read_file": {"researcher"},
    "write_file": {"researcher"},
    "edit_file": {"researcher"},
    "exec_shell_command": {"researcher"},
    "grep_search": {"researcher"},
    "file_glob_search": {"researcher"},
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
        self._bus_task: Optional[asyncio.Task] = None

    @property
    def bus_channel(self) -> str:
        return f"aria:bus:{self.session.session_id}"

    @property
    def stream_key(self) -> str:
        return f"aria:stream:{self.session.session_id}"

    def bind_context(self):
        return _active_orchestrator.set(self)

    @staticmethod
    def reset_context(token) -> None:
        if token is not None:
            _active_orchestrator.reset(token)

    async def _emit_hud_update(
        self,
        task_id: str,
        agent_role: str,
        status: str,
        progress_pct: int,
        current_step: str,
        active_tool: str = "",
        objective: str = "",
        result_summary: str = "",
        elapsed_ms: int = 0,
        tokens_used: int = 0,
    ) -> None:
        await self.session.emit(
            "subagent_update",
            timestamp_ms=int(time.time() * 1000),
            session_id=self.session.session_id,
            task_id=task_id,
            agent_role=agent_role,
            status=status,
            progress_pct=progress_pct,
            current_step=current_step,
            active_tool=active_tool,
            objective=objective,
            result_summary=result_summary,
            elapsed_ms=elapsed_ms,
            tokens_used=tokens_used,
        )

    async def start_bus_listener(self) -> None:
        """Subscribe to Redis Pub/Sub so worker completions and peer messages inject into session.inbox."""
        if self._bus_task and not self._bus_task.done():
            return
        self._bus_task = self.session.spawn_background_task(
            self._listen_redis_bus(),
            label=f"redis-bus:{str(self.session.session_id)[:8]}",
        )

    async def stop_bus_listener(self) -> None:
        if self._bus_task and not self._bus_task.done():
            self._bus_task.cancel()
        try:
            await self.redis.aclose()
        except Exception:
            pass

    async def publish_bus_event(
        self,
        event_type: str,
        sender_role: str,
        sender_task_id: str,
        payload: Dict[str, Any],
        target_role: str = "all",
    ) -> str:
        """Persist event to Redis Stream and broadcast over Redis Pub/Sub."""
        envelope = {
            "timestamp_ms": int(time.time() * 1000),
            "session_id": self.session.session_id,
            "event_type": event_type,
            "sender_role": sender_role,
            "sender_task_id": sender_task_id,
            "target_role": target_role,
            "payload": payload,
        }
        raw = json.dumps(envelope)
        entry_id = await self.redis.xadd(self.stream_key, {"envelope": raw}, maxlen=500, approximate=True)
        await self.redis.publish(self.bus_channel, raw)
        return str(entry_id)

    async def read_stream_history(self, limit: int = 15) -> List[Dict[str, Any]]:
        """Read recent inter-agent envelopes from the Redis Stream."""
        capped = max(1, min(int(limit), 50))
        entries = await self.redis.xrevrange(self.stream_key, count=capped)
        items: List[Dict[str, Any]] = []
        for entry_id, fields in reversed(entries):
            try:
                parsed = json.loads(fields.get("envelope", "{}"))
                parsed["stream_id"] = entry_id
                items.append(parsed)
            except Exception:
                continue
        return items

    async def _listen_redis_bus(self) -> None:
        """Forward relevant Redis Pub/Sub events into ARIA's non-blocking inbox."""
        pubsub = self.redis.pubsub()
        await pubsub.subscribe(self.bus_channel)
        try:
            async for msg in pubsub.listen():
                if msg.get("type") != "message":
                    continue
                try:
                    env = json.loads(msg["data"])
                except Exception:
                    continue

                ev_type = env.get("event_type")
                target = env.get("target_role", "all")
                sender = env.get("sender_role", "worker")
                tid = env.get("sender_task_id", "")
                data = env.get("payload", {})

                if ev_type == "worker_completed":
                    await self.session.enqueue_event(
                        {
                            "type": "background_result",
                            "source": f"subagent:{sender}:{tid[:8]}",
                            "content": (
                                f"[Sub-Agent '{sender}' ({tid[:8]}) completed]\n"
                                f"{data.get('summary', '')}"
                            ),
                        }
                    )
                elif ev_type == "agent_message" and target in ("aria", "all"):
                    await self.session.enqueue_event(
                        {
                            "type": "background_result",
                            "source": f"bus:{sender}:{tid[:8]}",
                            "content": (
                                f"[Agent Bus from '{sender}' | topic={data.get('topic', '')}]\n"
                                f"{data.get('message', '')}"
                            ),
                        }
                    )
        except asyncio.CancelledError:
            pass
        finally:
            await pubsub.unsubscribe(self.bus_channel)
            await pubsub.aclose()

    @classmethod
    def register_with_mcp(cls, mcp_manager: MCPToolManager) -> None:
        async def _dispatch(tool_name: str, raw_args: str) -> str:
            orch = _active_orchestrator.get()
            if orch is None:
                return json.dumps({"error": "No active SubAgentOrchestrator bound to this session."})

            args = json.loads(raw_args or "{}")

            if tool_name == "spawn_subagent":
                await orch.start_bus_listener()
                await orch.session.emit("status_update", content=f"Spawning {args.get('agent_role', 'worker')} sub-agent...",)
                task_id = await orch.spawn(
                    agent_role=args.get("agent_role", "researcher"),
                    objective=args.get("objective", ""),
                    model_name=orch.session.active_draft.get("model") or "ARIA-27B-Multimodal",
                    allowed_tools=args.get("allowed_tools"),
                    reasoning_effort=args.get("reasoning_effort"),
                )
                return json.dumps({"task_id": task_id, "status": "running", "bus": orch.bus_channel})

            if tool_name == "check_subagent_status":
                raw_tid = args.get("task_id")
                if raw_tid and _parse_uuid(raw_tid) is None:
                    workers = await cls.get_session_workers(orch.session.session_id)
                    return json.dumps(
                        {
                            "warning": f"'{raw_tid}' is not a valid UUID; listing all workers.",
                            "workers": workers,
                        }
                    )
                workers = await cls.get_session_workers(orch.session.session_id, task_id=raw_tid)
                return json.dumps({"workers": workers})

            if tool_name == "cancel_subagent":
                raw_tid = args.get("task_id", "")
                if _parse_uuid(raw_tid) is None:
                    return json.dumps({"error": f"Invalid task_id '{raw_tid}'."})
                ok = await orch.cancel_worker(raw_tid)
                return json.dumps({"task_id": raw_tid, "cancelled": ok})

            return json.dumps({"error": f"Unhandled orchestrator tool: {tool_name}"})

        for schema in ORCHESTRATOR_TOOLS:
            t_name = schema["function"]["name"]
            mcp_manager.register_virtual_tool(schema, lambda raw_args, name=t_name: _dispatch(name, raw_args), eager=False,)

    async def _execute_worker_bus_tool(self, tool_name: str, raw_args: str) -> str:
        w_ctx = _active_worker_ctx.get() or {"role": "worker", "task_id": "unknown"}
        args = json.loads(raw_args or "{}")

        if tool_name == "publish_agent_message":
            entry_id = await self.publish_bus_event(
                event_type="agent_message",
                sender_role=w_ctx["role"],
                sender_task_id=w_ctx["task_id"],
                target_role=args.get("target_role", "all"),
                payload={
                    "topic": args.get("topic", "update"),
                    "message": args.get("message", ""),
                },
            )
            return json.dumps({"published": True, "stream_id": entry_id})

        if tool_name == "read_agent_bus":
            messages = await self.read_stream_history(limit=args.get("limit", 15))
            return json.dumps({"messages": messages})

        return json.dumps({"error": f"Unknown bus tool: {tool_name}"})

    @staticmethod
    async def ensure_schema() -> None:
        if not db.pool:
            return
        async with db.pool.acquire() as conn:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS public.agent_task_ledger (
                    id serial PRIMARY KEY,
                    task_id uuid NOT NULL UNIQUE,
                    session_id text NOT NULL,
                    spawn_turn_id integer REFERENCES public.conversation_turns(id) ON DELETE SET NULL,
                    parent_task_id uuid,
                    agent_role text NOT NULL,
                    model_name text,
                    objective text NOT NULL,
                    status text NOT NULL DEFAULT 'queued',
                    progress_pct integer NOT NULL DEFAULT 0,
                    current_step text DEFAULT '',
                    active_tool text DEFAULT '',
                    artifact_path text,
                    max_tokens integer DEFAULT 0,
                    tokens_used integer DEFAULT 0,
                    result_summary text,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now(),
                    completed_at timestamptz
                );
                CREATE INDEX IF NOT EXISTS idx_agent_task_ledger_session
                    ON public.agent_task_ledger (session_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS public.agent_task_events (
                    id serial PRIMARY KEY,
                    task_id uuid NOT NULL REFERENCES public.agent_task_ledger(task_id) ON DELETE CASCADE,
                    step_num integer NOT NULL,
                    event_type text NOT NULL,
                    tool_name text,
                    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
                    tokens_delta integer DEFAULT 0,
                    created_at timestamptz NOT NULL DEFAULT now()
                );
                CREATE INDEX IF NOT EXISTS idx_agent_task_events_task
                    ON public.agent_task_events (task_id, id ASC);
                """
            )

    @staticmethod
    async def get_task_events(task_id: str, limit: int = 100) -> List[Dict[str, Any]]:
        tid = _parse_uuid(task_id)
        if not db.pool or tid is None:
            return []
        async with db.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT id, task_id::text AS task_id, step_num, event_type,
                       tool_name, payload, tokens_delta, created_at
                FROM public.agent_task_events
                WHERE task_id = $1::uuid
                ORDER BY id ASC
                LIMIT $2
                """,
                tid,
                limit,
            )
        results = []
        for r in rows:
            item = dict(r)
            if item.get("created_at"):
                item["created_at"] = item["created_at"].isoformat()
            payload_val = item.get("payload")
            if isinstance(payload_val, str):
                try:
                    payload_val = json.loads(payload_val)
                except Exception:
                    payload_val = {"raw": payload_val}
            payload_dict = payload_val if isinstance(payload_val, dict) else {}
            item["summary"] = (
                payload_dict.get("summary")
                or payload_dict.get("arguments")
                or item.get("event_type", "")
            )
            item["payload"] = json.dumps(payload_dict)
            results.append(item)
        return results

    @staticmethod
    async def get_session_workers(
        session_id: str, task_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        if not db.pool or not session_id:
            return []
        sid_str = str(session_id)
        async with db.pool.acquire() as conn:
            if task_id:
                tid = _parse_uuid(task_id)
                if tid is None:
                    return []
                rows = await conn.fetch(
                    """
                    SELECT task_id::text AS task_id,
                           session_id,
                           agent_role,
                           model_name,
                           objective,
                           status,
                           progress_pct,
                           COALESCE(current_step, '') AS current_step,
                           COALESCE(active_tool, '') AS active_tool,
                           COALESCE(result_summary, '') AS result_summary,
                           COALESCE(tokens_used, 0) AS tokens_used,
                           COALESCE(
                               EXTRACT(EPOCH FROM (COALESCE(completed_at, now()) - created_at)) * 1000,
                               0
                           )::bigint AS elapsed_ms,
                           created_at,
                           updated_at,
                           completed_at
                    FROM public.agent_task_ledger
                    WHERE session_id = $1 AND task_id = $2::uuid
                    """,
                    sid_str,
                    tid,
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT task_id::text AS task_id,
                           session_id,
                           agent_role,
                           model_name,
                           objective,
                           status,
                           progress_pct,
                           COALESCE(current_step, '') AS current_step,
                           COALESCE(active_tool, '') AS active_tool,
                           COALESCE(result_summary, '') AS result_summary,
                           COALESCE(tokens_used, 0) AS tokens_used,
                           COALESCE(
                               EXTRACT(EPOCH FROM (COALESCE(completed_at, now()) - created_at)) * 1000,
                               0
                           )::bigint AS elapsed_ms,
                           created_at,
                           updated_at,
                           completed_at
                    FROM public.agent_task_ledger
                    WHERE session_id = $1
                    ORDER BY created_at DESC
                    LIMIT 25
                    """,
                    sid_str,
                )
        results = []
        for r in rows:
            item = dict(r)
            for ts_col in ("created_at", "updated_at", "completed_at"):
                if item.get(ts_col):
                    item[ts_col] = item[ts_col].isoformat()
            results.append(item)
        return results

    async def _resolve_latest_spawn_turn_id(self, conn) -> Optional[int]:
        if not self.session.session_id:
            return None
        try:
            row = await conn.fetchrow(
                """
                SELECT id FROM public.conversation_turns
                WHERE session_id = $1
                  AND role = 'assistant'
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                """,
                str(self.session.session_id),
            )
            return int(row["id"]) if row else None
        except Exception as exc:
            print(f"[Orchestrator] spawn_turn_id lookup skipped: {exc}")
            return None

    async def _record_step_event(
        self,
        task_id: str,
        step_num: int,
        event_type: str,
        summary: str,
        tool_name: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
        tokens_delta: int = 0,
    ) -> None:
        tid = _parse_uuid(task_id)
        full_payload = {"summary": summary, **(payload or {})}

        if db.pool and tid is not None:
            try:
                async with db.pool.acquire() as conn:
                    await conn.execute(
                        """
                        INSERT INTO public.agent_task_events
                            (task_id, step_num, event_type, tool_name, payload, tokens_delta)
                        VALUES ($1::uuid, $2, $3, $4, $5::jsonb, $6)
                        """,
                        tid,
                        step_num,
                        event_type,
                        tool_name,
                        json.dumps(full_payload),
                        int(tokens_delta),
                    )
            except Exception as e:
                print(f"[Orchestrator] Failed to insert step event for {task_id}: {e}")

        await self.publish_bus_event(
            event_type="step_event",
            sender_role=self._worker_meta.get(task_id, {}).get("agent_role", "worker"),
            sender_task_id=task_id,
            payload={
                "step_num": step_num,
                "sub_event": event_type,
                "tool_name": tool_name,
                "summary": summary,
            },
        )

    async def spawn(
        self,
        agent_role: str,
        objective: str,
        model_name: str,
        allowed_tools: Optional[List[str]] = None,
        reasoning_effort: Optional[str] = None,
    ) -> str:
        effective_effort = (
            reasoning_effort.strip().lower()
            if reasoning_effort
            else SUBAGENT_ROLE_EFFORT.get(agent_role, "medium")
        )
        task_id = str(uuid.uuid4())
        tid = uuid.UUID(task_id)
        sid_str = str(self.session.session_id)

        if db.pool:
            async with db.pool.acquire() as conn:
                spawn_turn_id = await self._resolve_latest_spawn_turn_id(conn)
                await conn.execute(
                    """
                    INSERT INTO public.agent_task_ledger
                        (task_id, session_id, spawn_turn_id, agent_role, model_name, objective, status, progress_pct, current_step)
                    VALUES ($1::uuid, $2, $3, $4, $5, $6, 'queued', 0, 'Queued')
                    """,
                    tid,
                    sid_str,
                    spawn_turn_id,
                    agent_role,
                    model_name,
                    objective,
                )

        self._worker_meta[task_id] = {
            "agent_role": agent_role,
            "objective": objective,
            "model_name": model_name,
            "started_ts": time.monotonic(),
        }

        await self._emit_hud_update(
            task_id=task_id,
            agent_role=agent_role,
            status="queued",
            progress_pct=0,
            current_step="Queued",
            objective=objective,
        )

        task = self.session.spawn_background_task(
            self._run_worker(task_id, agent_role, objective, model_name, allowed_tools, effective_effort),
            label=f"subagent:{agent_role}:{task_id[:8]}",
        )
        self.active_workers[task_id] = task
        task.add_done_callback(lambda _t, k=task_id: self.active_workers.pop(k, None))

        await self._record_step_event(
            task_id, 0, "spawned", f"Spawned {agent_role} worker: {objective[:120]}"
        )
        return task_id

    def _filter_worker_tools(
        self, agent_role: str, allowed_tools: Optional[List[str]]
    ) -> List[Dict[str, Any]]:
        allow_set = set(allowed_tools) if allowed_tools else None
        filtered: List[Dict[str, Any]] = []

        for tool_def in self.mcp.openai_tools:
            name = tool_def.get("function", {}).get("name", "")
            if not name or name in ("spawn_subagent", "check_subagent_status", "cancel_subagent"):
                continue
            restricted_roles = ROLE_RESTRICTED_TOOLS.get(name)
            if restricted_roles and agent_role not in restricted_roles:
                continue
            if allow_set is not None and name not in allow_set:
                continue
            filtered.append(tool_def)

        return filtered + WORKER_BUS_TOOLS

    @staticmethod
    def _trim_worker_messages(
        messages: List[Dict[str, Any]], token_budget: int
    ) -> List[Dict[str, Any]]:
        """Drop middle tool exchanges if worker context approaches the slot limit."""
        char_budget = max(8000, int(token_budget * 3.5))
        while len(messages) > 6:
            total_chars = sum(len(json.dumps(m, default=str)) for m in messages)
            if total_chars <= char_budget:
                break
            del messages[2:4]
        return messages

    async def _run_worker(
        self,
        task_id: str,
        agent_role: str,
        objective: str,
        model_name: str,
        allowed_tools: Optional[List[str]] = None,
        reasoning_effort: str = "medium",
    ) -> None:
        tid = _parse_uuid(task_id)
        ctx_token = _active_worker_ctx.set({"role": agent_role, "task_id": task_id})
        max_steps = 25
        assistant_text = ""
        started_ts = self._worker_meta.get(task_id, {}).get(
            "started_ts", time.monotonic()
        )
        
        session_token = RobinhoodSimService.bind_session(self.session)
        sub_token = RobinhoodSimService.bind_subagent(task_id, agent_role)
        proc_token = RobinhoodSimService.bind_process(executor_type="SUBAGENT", process_name=f"worker:{agent_role}",task_description=objective[:160],)

        def elapsed_ms() -> int:
            return int((time.monotonic() - started_ts) * 1000)

        try:
            if db.pool and tid is not None:
                async with db.pool.acquire() as conn:
                    await conn.execute(
                        """
                        UPDATE public.agent_task_ledger
                        SET status = 'running',
                            current_step = 'Running',
                            updated_at = now()
                        WHERE task_id = $1::uuid
                        """,
                        tid,
                    )

            await self._emit_hud_update(
                task_id=task_id,
                agent_role=agent_role,
                status="running",
                progress_pct=5,
                current_step="Initializing worker...",
                objective=objective,
                elapsed_ms=elapsed_ms(),
            )

            system_prompt = SUBAGENT_PROFILES.get(agent_role, SUBAGENT_PROFILES["researcher"])
            prior_bus = await self.read_stream_history(limit=10)
            bus_context = ""
            if prior_bus:
                bus_context = (
                    "\n\nRecent Session Redis Bus Messages:\n"
                    + json.dumps(prior_bus, indent=2)
                )

            messages: List[Dict[str, Any]] = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": f"Objective:\n{objective}{bus_context}"},
            ]
            worker_tools = self._filter_worker_tools(agent_role, allowed_tools)
            
            # Auto-mount the 6 lightweight starter tools for quant workers
            if agent_role == "quant":
                existing_names = {
                    t["function"]["name"]
                    for t in worker_tools
                    if isinstance(t, dict) and "function" in t
                }
                for starter_name in QUANT_STARTER_TOOLS:
                    if starter_name not in existing_names:
                        schema = self.mcp.get_schemas_by_names([starter_name])
                        if schema:
                            worker_tools.append(schema)
                            existing_names.add(starter_name)
            
            slot_ctx_limit = await Adapter.get_slot_ctx_size(model_name, headroom_ratio=0.80)
            file_streamer = ToolCallFileStreamer()

            final_text = ""
            for step in range(1, max_steps + 1):
                messages = self._trim_worker_messages(messages, slot_ctx_limit)
                progress = min(95, int((step / max_steps) * 100))
                step_label = f"Step {step}/{max_steps}"

                if db.pool and tid is not None:
                    async with db.pool.acquire() as conn:
                        await conn.execute(
                            """
                            UPDATE public.agent_task_ledger
                            SET progress_pct = $2,
                                current_step = $3,
                                active_tool = '',
                                updated_at = now()
                            WHERE task_id = $1::uuid
                            """,
                            tid,
                            progress,
                            step_label,
                        )

                await self._emit_hud_update(
                    task_id=task_id,
                    agent_role=agent_role,
                    status="running",
                    progress_pct=progress,
                    current_step=step_label,
                    objective=objective,
                    elapsed_ms=elapsed_ms(),
                )

                assistant_text = ""
                tool_calls: List[Dict[str, Any]] = []
                file_streamer = ToolCallFileStreamer()

                async for ev in Adapter.call_llm_events(
                    model_name=model_name,
                    messages=messages,
                    tools=worker_tools,
                    allow_default_tools=False,
                    reasoning_control=False,
                    reasoning_effort=reasoning_effort,
                ):
                    ev_type = ev.get("type")
                    if ev_type == "content":
                        assistant_text += ev.get("chunk", "")
                    elif ev_type == "tool_call_delta":
                        await file_streamer.feed_delta(
                            self.session,
                            ev.get("index", 0),
                            ev.get("name"),
                            ev.get("arguments_delta"),
                        )
                    elif ev_type == "tool_call":
                        tool_calls.append(ev["tool_call"])

                if not tool_calls:
                    final_text = (
                        assistant_text.strip()
                        or "Task completed with no text output."
                    )
                    break

                formatted_tcs = [
                    {
                        "id": tc["id"] or f"call_{uuid.uuid4().hex[:8]}",
                        "type": "function",
                        "function": {
                            "name": tc["name"],
                            "arguments": tc["arguments"],
                        },
                    }
                    for tc in tool_calls
                ]
                messages.append(
                    {
                        "role": "assistant",
                        "content": assistant_text or None,
                        "tool_calls": formatted_tcs,
                    }
                )

                for tc_obj in formatted_tcs:
                    t_name = tc_obj["function"]["name"]
                    t_args = tc_obj["function"]["arguments"]

                    if db.pool and tid is not None:
                        async with db.pool.acquire() as conn:
                            await conn.execute(
                                """
                                UPDATE public.agent_task_ledger
                                SET active_tool = $2,
                                    current_step = $3,
                                    updated_at = now()
                                WHERE task_id = $1::uuid
                                """,
                                tid,
                                t_name[:200],
                                f"Running {t_name}",
                            )

                    await self._emit_hud_update(
                        task_id=task_id,
                        agent_role=agent_role,
                        status="running",
                        progress_pct=progress,
                        current_step=f"Running {t_name}",
                        active_tool=t_name,
                        objective=objective,
                        elapsed_ms=elapsed_ms(),
                    )

                    await self._record_step_event(
                        task_id,
                        step,
                        "tool_call",
                        f"Calling {t_name}",
                        tool_name=t_name,
                        payload={"arguments": t_args[:1000]},
                    )

                    if t_name in ("publish_agent_message", "read_agent_bus"):
                        tool_output = await self._execute_worker_bus_tool(
                            t_name, t_args
                        )
                    else:
                        tool_output = await self.mcp.execute_tool(t_name, t_args)

                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc_obj["id"],
                            "name": t_name,
                            "content": str(tool_output)[:16000],
                        }
                    )
            else:
                final_text = (
                    assistant_text.strip()
                    or f"Reached max step limit ({max_steps})."
                )
                
            for rel_p in file_streamer.get_tracked_paths():
                set_file_generating(rel_p, False)
                await self.session.emit("file_stream_end", path=rel_p)

            if db.pool and tid is not None:
                async with db.pool.acquire() as conn:
                    await conn.execute(
                        """
                        UPDATE public.agent_task_ledger
                        SET status = 'completed',
                            progress_pct = 100,
                            current_step = 'Completed',
                            active_tool = '',
                            result_summary = $2,
                            updated_at = now(),
                            completed_at = now()
                        WHERE task_id = $1::uuid
                        """,
                        tid,
                        final_text,
                    )

            await self._emit_hud_update(
                task_id=task_id,
                agent_role=agent_role,
                status="completed",
                progress_pct=100,
                current_step="Completed",
                objective=objective,
                result_summary=final_text[:1000],
                elapsed_ms=elapsed_ms(),
            )

            await self._record_step_event(
                task_id, max_steps, "completed", final_text[:300]
            )
            await self.publish_bus_event(
                event_type="worker_completed",
                sender_role=agent_role,
                sender_task_id=task_id,
                target_role="aria",
                payload={"summary": final_text},
            )

        except asyncio.CancelledError:
            if db.pool and tid is not None:
                async with db.pool.acquire() as conn:
                    await conn.execute(
                        """
                        UPDATE public.agent_task_ledger
                        SET status = 'cancelled',
                            current_step = 'Cancelled',
                            active_tool = '',
                            updated_at = now(),
                            completed_at = now()
                        WHERE task_id = $1::uuid AND status IN ('queued', 'running')
                        """,
                        tid,
                    )
            await self._emit_hud_update(
                task_id=task_id,
                agent_role=agent_role,
                status="cancelled",
                progress_pct=0,
                current_step="Cancelled",
                objective=objective,
                elapsed_ms=elapsed_ms(),
                )
            await self.publish_bus_event(
                event_type="worker_cancelled",
                sender_role=agent_role,
                sender_task_id=task_id,
                target_role="aria",
                payload={"reason": "cancelled"},
                )
            raise
        
        except Exception as e:
            err_msg = str(e)
            if db.pool and tid is not None:
                async with db.pool.acquire() as conn:
                    await conn.execute(
                        """
                        UPDATE public.agent_task_ledger
                        SET status = 'failed',
                        current_step = 'Failed',
                        active_tool = '',
                        result_summary = $2,
                        updated_at = now(),
                        completed_at = now()
                        WHERE task_id = $1::uuid
                        """,
                        tid,
                        err_msg,
                        )
            await self._emit_hud_update(
                task_id=task_id,
                agent_role=agent_role,
                status="failed",
                progress_pct=0,
                current_step="Failed",
                objective=objective,
                result_summary=err_msg[:500],
                elapsed_ms=elapsed_ms(),
                )
            await self._record_step_event(
                task_id, 0, "error", f"Worker failed: {err_msg[:300]}"
                )    
            await self.publish_bus_event(
                event_type="worker_completed",
                sender_role=agent_role,
                sender_task_id=task_id,
                target_role="aria",
                payload={"summary": f"Sub-agent failed with error: {err_msg}"},
                )
        finally:
            for rel_p in file_streamer.get_tracked_paths():
                set_file_generating(rel_p, False)
                await self.session.emit("file_stream_end", path=rel_p)
            _active_worker_ctx.reset(ctx_token)
            RobinhoodSimService.reset_process(proc_token)
            RobinhoodSimService.reset_subagent(sub_token)
            RobinhoodSimService.reset_session(session_token)
                
    async def cancel_worker(self, task_id: str) -> bool:
        task = self.active_workers.get(task_id)
        if task and not task.done():
            task.cancel()
            return True

        tid = _parse_uuid(task_id)
        if db.pool and tid is not None:
            async with db.pool.acquire() as conn:
                res = await conn.execute(
                    """
                    UPDATE public.agent_task_ledger
                    SET status = 'cancelled', status_note = 'Cancelled', completed_at = now()
                    WHERE id = $1::uuid AND status IN ('queued', 'running')
                    """,
                    tid,
                )
                return res.endswith("1")
        return False

    async def cancel_all(self) -> None:
        tasks = list(self.active_workers.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.active_workers.clear()

    async def _emit_worker_update(
        self,
        task_id: str,
        agent_role: str,
        status: str,
        progress_pct: int,
        current_step: str,
        objective: str = "",
        result_summary: str = "",
        active_tool: str = "",
        elapsed_ms: int = 0,
    ) -> None:
        await self.session.emit(
            "subagent_update",
            timestamp_ms=int(time.time() * 1000),
            session_id=self.session.session_id,
            task_id=task_id,
            agent_role=agent_role,
            status=status,
            progress_pct=progress_pct,
            current_step=current_step,
            active_tool=active_tool,
            objective=objective,
            result_summary=result_summary,
            elapsed_ms=elapsed_ms,
        )
