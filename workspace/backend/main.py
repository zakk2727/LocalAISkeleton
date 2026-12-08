import os
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Query
from fastapi.middleware.cors import CORSMiddleware
from starlette.websockets import WebSocketState
from adapters.adapter import Adapter, LLAMA_SERVER_TOOL_NAMES
from config import settings
from processor.processor import ContextProcessor
from core.database import db
from core.conversation_store import ConversationStore
from core.compactor import ContextCompactor
import json
import asyncio
import uuid
import time
from enum import Enum
from typing import List, Dict, Optional
from mcp_manager import MCPToolManager
from contextlib import asynccontextmanager

import base64
import re
import httpx

from agent.orchestrator import SubAgentOrchestrator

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

ORCHESTRATOR_TOOL_NAMES = {t["function"]["name"] for t in ORCHESTRATOR_TOOLS}


TTS_BASE_URL = os.getenv("TTS_BASE_URL", "http://aria-tts-engine:8880")
TTS_VOICE = os.getenv("TTS_VOICE", "af_heart")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_MARKDOWN_CLEAN_RE = re.compile(r"[*`#_~>|]+")

compactor = ContextCompactor(default_max_ctx=65536)

mcp_manager = MCPToolManager()

@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.connect()
    await SubAgentOrchestrator.ensure_schema()
    await mcp_manager.startup()
    yield
    await mcp_manager.shutdown()
    await db.disconnect()

app = FastAPI(lifespan=lifespan)

# Allow the frontend to connect
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"],)

# Initialize the processor
processor = ContextProcessor()

#SYSTEM_PROMPT = """You are a conversational partner living on the user's computer. 
#You do not wait to be spoken to; you can chime in naturally.
#If you receive a [SYSTEM_IMPULSE] trigger and have nothing interesting, relevant, or natural to say, output ONLY the exact token: <SILENCE>"""

@app.get("/health")
async def health_check():
    return {"status": "ok", "message": "Backend is running"}

@app.get("/models")
async def list_models():
    return [{"name": m.name, "id": m.model_id} for m in settings.instances]

@app.get("/conversations")
async def list_conversations(user_id: str = "zakk", limit: int = 50):
    return await ConversationStore.list_conversations(user_id=user_id, limit=limit)

@app.get("/conversations/{session_id}")
async def get_conversation(session_id: str):
    turns = await ConversationStore.get_session_turns(session_id)
    return {"session_id": session_id, "turns": turns}

@app.get("/sessions/{session_id}/agents")
async def list_session_agents(session_id: str):
    default_model = settings.instances[0].name if settings.instances else "ARIA-27B-Multimodal"
    workers = await SubAgentOrchestrator.get_session_workers(session_id)
    return {"session_id": session_id, "root_node": {"id": "aria_core", "label": default_model, "status": "active"}, "workers": workers,}
    
@app.get("/tasks/{task_id}/events")
async def get_subagent_events(task_id: str):
    events = await SubAgentOrchestrator.get_task_events(task_id)
    return {"task_id": task_id, "events": events}


class SessionState(str, Enum):
    IDLE = "idle"
    STREAMING = "streaming"
    INTERRUPTED = "interrupted"
    AWAITING_USER = "awaiting_user"
    

class SentenceTtsStreamer:
    """Buffers final assistant text into sentences and streams PCM16 audio over WebSocket."""

    def __init__(self, session: "AgentSession"):
        self.session = session
        self._text_buf = ""
        self._queue: asyncio.Queue[Optional[str]] = asyncio.Queue()
        self._worker_task: Optional[asyncio.Task] = None
        self._seq = 0
        self._cancelled = False

    def start(self):
        if self._worker_task is None or self._worker_task.done():
            self._cancelled = False
            self._worker_task = asyncio.create_task(self._worker())

    def push_text(self, chunk: str):
        if self._cancelled or not chunk:
            return
        self._text_buf += chunk
        parts = _SENTENCE_SPLIT_RE.split(self._text_buf)
        # Keep the trailing incomplete fragment in _text_buf
        self._text_buf = parts.pop()
        for sentence in parts:
            cleaned = self._clean_for_speech(sentence)
            if cleaned:
                self._queue.put_nowait(cleaned)

    async def finish(self):
        if self._cancelled:
            return
        remainder = self._clean_for_speech(self._text_buf)
        self._text_buf = ""
        if remainder:
            self._queue.put_nowait(remainder)
        self._queue.put_nowait(None)  # Sentinel
        if self._worker_task:
            await self._worker_task

    async def cancel(self):
        self._cancelled = True
        self._text_buf = ""
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        if self._worker_task and not self._worker_task.done():
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
        await self.session.emit("audio_stop")

    @staticmethod
    def _clean_for_speech(text: str) -> str:
        # Strip code blocks and markdown formatting so TTS reads natural prose
        text = re.sub(r"```[\s\(\S\)]*?```", " code block omitted. ", text)
        text = _MARKDOWN_CLEAN_RE.sub("", text)
        return " ".join(text.split()).strip()

    async def _worker(self):
        async with httpx.AsyncClient(timeout=30.0) as client:
            while not self._cancelled:
                sentence = await self._queue.get()
                if sentence is None or self._cancelled:
                    break
                try:
                    async with client.stream(
                        "POST",
                        f"{TTS_BASE_URL}/v1/audio/speech",
                        json={
                            "model": "kokoro",
                            "input": sentence,
                            "voice": TTS_VOICE,
                            "response_format": "pcm",  # Raw 24kHz 16-bit signed mono PCM
                            "speed": 1.05,
                        },
                    ) as resp:
                        resp.raise_for_status()
                        async for pcm_bytes in resp.aiter_bytes(chunk_size=8192):
                            if self._cancelled:
                                break
                            if not pcm_bytes:
                                continue
                            # Ensure even byte count for Int16 PCM alignment
                            if len(pcm_bytes) % 2 != 0:
                                pcm_bytes = pcm_bytes[:-1]
                            if not pcm_bytes:
                                continue
                            self._seq += 1
                            await self.session.emit(
                                "audio_chunk",
                                format="pcm_s16le",
                                sample_rate=24000,
                                seq=self._seq,
                                data=base64.b64encode(pcm_bytes).decode("ascii"),
                            )
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    print(f"[ARIA-TTS] Synthesis error: {exc}")
    
class AgentSession:
    def __init__(self, websocket: WebSocket, session_id: Optional[str] = None, user_id: str = "zakk"):
        self.ws = websocket
        self.session_id = session_id or str(uuid.uuid4())
        self.user_id = user_id
        self.state = SessionState.IDLE

        self.history: List[Dict] = []
        self.history_lock = asyncio.Lock()
        self.last_msg_id: Optional[str] = None

        # Concurrency & Barge-in primitives
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.dialogue_task: Optional[asyncio.Task] = None
        self.bg_tasks: set[asyncio.Task] = set()
        self.pending_question: Optional[asyncio.Future] = None
        self.last_activity_ts: float = time.monotonic()

        # Staging buffer for active stream (prevents polluting self.history on barge-in)
        self.active_draft: Dict = {"content": "", "reasoning": "", "tool_calls": [], "model": None,}
        self.active_tts: Optional[SentenceTtsStreamer] = None
        self.tts_enabled: bool = True
        self.send_lock = asyncio.Lock()
        
        self._meta_task: Optional[asyncio.Task] = None
        
        self.orchestrator = SubAgentOrchestrator(self, mcp_manager)
        for t in ORCHESTRATOR_TOOLS:
            LLAMA_SERVER_TOOL_NAMES.add(t["function"]["name"])

    def schedule_metadata_emit(self, include_active_draft: bool = True):
        """Runs context metric calculation off the event loop and emits 'metadata' asynchronously."""
        if getattr(self, "_meta_task", None) and not self._meta_task.done():
            # Skip if a calculation is already in flight; the latest state will be picked up next
            return

        snapshot = [dict(m) for m in self.history]
        if include_active_draft:
            draft_text = self.active_draft.get("content", "")
            draft_reasoning = self.active_draft.get("reasoning", "")
            combined_draft = f"{draft_reasoning}\n{draft_text}".strip()
            if combined_draft:
                snapshot.append({"role": "assistant", "content": combined_draft})

        async def _compute_and_emit():
            try:
                segments, metrics = await asyncio.to_thread(processor.process_context, snapshot)
                await self.emit(
                    "metadata",
                    session_id=self.session_id,
                    context_segments=[
                        {
                            "id": s.id,
                            "content": s.content,
                            "level": s.level.value,
                            "original_index": s.original_index,
                            "token_count": s.token_count,
                            "compressed_count": s.compressed_count,
                        }
                        for s in segments
                    ],
                    metrics={
                        "total_raw": metrics.total_raw_tokens,
                        "total_compressed": metrics.total_compressed_tokens,
                        "efficiency": metrics.efficiency_ratio,
                        "warning": metrics.warning_level,
                    },
                )
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                print(f"[ARIA] Background metadata emit error: {exc}")

        self._meta_task = asyncio.create_task(_compute_and_emit())

    def touch_activity(self):
        self.last_activity_ts = time.monotonic()

    async def sanitize_history_structure(self):
        """
        Context Pollution Guard:
        1. Repairs any orphaned assistant tool_calls lacking matching tool responses.
        2. Merges consecutive user messages caused by barge-in interruptions.
        """
        async with self.history_lock:
            if not self.history:
                return

            repaired: List[Dict] = []
            i = 0
            while i < len(self.history):
                msg = self.history[i]

                # Merge consecutive user messages into one clean turn
                if msg["role"] == "user" and repaired and repaired[-1]["role"] == "user":
                    repaired[-1]["content"] = f"{repaired[-1]['content']}\n{msg['content']}".strip()
                    i += 1
                    continue

                repaired.append(msg)

                # Check if assistant emitted tool_calls
                if msg["role"] == "assistant" and msg.get("tool_calls"):
                    expected_ids = {tc["id"] for tc in msg["tool_calls"]}
                    seen_ids = set()
                    j = i + 1
                    while j < len(self.history) and self.history[j]["role"] == "tool":
                        seen_ids.add(self.history[j].get("tool_call_id"))
                        j += 1

                    # Inject synthetic cancellation results for any interrupted tool_calls
                    missing_ids = expected_ids - seen_ids
                    for mid in missing_ids:
                        repaired.append({"role": "tool", "tool_call_id": mid, "content": json.dumps({"status": "interrupted_by_user"}),})

                i += 1

            self.history = repaired

    async def commit_interrupted_draft(self):
        """
        Salvages high-value partial output or reasoning if the user barges in mid-stream,
        or discards tiny fragments so false starts don't pollute context.
        """
        raw_text = self.active_draft.get("content", "").strip()
        raw_reasoning = self.active_draft.get("reasoning", "").strip() or None
        model_name = self.active_draft.get("model")

        # Reset staging buffer immediately
        self.active_draft = {"content": "", "reasoning": "", "tool_calls": [], "model": None}

        has_useful_text = len(raw_text) >= 40
        has_useful_reasoning = raw_reasoning is not None and len(raw_reasoning) >= 80

        if not has_useful_text and not has_useful_reasoning:
            return

        if has_useful_text:
            cleaned_text, _ = compactor.sanitize_unfinished_output(raw_text)
            cleaned_text = (
                cleaned_text.replace("\n\n[Output trimmed at context boundary — continuing from saved state]", "").rstrip()
                + " [Interrupted by user]"
            )
        else:
            cleaned_text = "[Interrupted by user]"

        async with self.history_lock:
            self.history.append({"role": "assistant", "content": cleaned_text})

        await self.record_turn(
            role="assistant",
            content=cleaned_text,
            reasoning=raw_reasoning,
            model=model_name,
        )

    async def barge_in(self):
        """Immediately halts active foreground generation, TTS playback, and cleans context state."""
        try:
            self.state = SessionState.INTERRUPTED
            was_speaking = self.active_tts is not None and not getattr(self.active_tts, "_cancelled", True)

            if self.active_tts is not None:
                self.active_tts._cancelled = True  # Stop worker loop immediately without awaiting yet

            if self.dialogue_task and not self.dialogue_task.done():
                self.dialogue_task.cancel()
                try:
                    await self.dialogue_task
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    print(f"[ARIA] Dialogue task cancel warning: {exc}")

            if self.active_tts is not None:
                try:
                    await self.active_tts.cancel()
                except Exception:
                    pass
                self.active_tts = None

            try:
                await self.commit_interrupted_draft()
                await self.sanitize_history_structure()
            except Exception as exc:
                print(f"[ARIA] Interrupted draft cleanup warning: {exc}")

            self.state = SessionState.IDLE
            await self.emit("interrupted", session_id=self.session_id)
        except Exception as exc:
            print(f"[ARIA] Non-fatal barge_in error: {exc}")
            self.state = SessionState.IDLE
            await self.emit("interrupted", session_id=self.session_id)

    def spawn_background_task(self, coro, label: str):
        """Runs slow tools/sub-agents without blocking conversation turns."""
        task = asyncio.create_task(coro)
        self.bg_tasks.add(task)

        def _on_done(t: asyncio.Task):
            self.bg_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                summary = f"Background task '{label}' failed: {exc}" if exc else f"Background task '{label}' completed: {t.result()}"
                self.inbox.put_nowait({"type": "system_impulse", "prompt": f"[BACKGROUND_EVENT] {summary}",})

        task.add_done_callback(_on_done)
        
    async def run_spontaneous_impulse(self, trigger_reason: str, model_name: str):
        """
        Evaluates whether ARIA should chime in spontaneously.
        If the model outputs <SILENCE>, nothing is emitted or saved to history.
        """
        if self.state != SessionState.IDLE or not self.history:
            return

        async with self.history_lock:
            probe_history = list(self.history) + [
                {
                    "role": "user",
                    "content": (
                        f"[SPONTANEOUS_IMPULSE: {trigger_reason}] "
                        "You may chime in naturally if you have a useful insight, follow-up, or update. "
                        "If nothing needs to be said right now, output ONLY: <SILENCE>"
                    ),
                }
            ]

        chunks: List[str] = []
        try:
            async for event in Adapter.call_llm_events(model_name, probe_history, tools=None):
                if self.state != SessionState.IDLE:
                    # User started speaking while impulse was thinking—abort silently
                    return
                if event["type"] == "content":
                    chunks.append(event["chunk"])
        except Exception as exc:
            print(f"[ARIA] Spontaneous impulse skipped ({model_name}): {exc}")
            return

        reply = "".join(chunks).strip()
        if not reply or "<SILENCE>" in reply:
            return

        # Commit spontaneous interjection to history, DB, and UI
        async with self.history_lock:
            self.history.append({"role": "assistant", "content": reply})
        await self.record_turn(role="assistant", content=reply, model=model_name)
        await self.emit("spontaneous_message", content=reply, session_id=self.session_id)
        self.touch_activity()

    def _resolve_max_ctx(self, model_name: str, override_ctx: Optional[int] = None) -> int:
        if override_ctx:
            return override_ctx
        for inst in settings.instances:
            if inst.name == model_name and getattr(inst, "ctx_size", None):
                return int(inst.ctx_size)
        return compactor.default_max_ctx
    
    def _get_processor_history(self) -> List[Dict[str, str]]:
        """Ensures every message passed to ContextProcessor has a string 'content' key."""
        normalized: List[Dict[str, str]] = []
        for msg in self.history:
            content = msg.get("content")
            if content is None:
                if msg.get("tool_calls"):
                    names = [
                        tc.get("function", {}).get("name", "tool")
                        for tc in msg["tool_calls"]
                    ]
                    content = f"[Tool call: {', '.join(names)}]"
                else:
                    content = ""
            normalized.append({
                "role": msg.get("role", "user"),
                "content": str(content),
            })
        return normalized

    async def load_existing_history(self):
        """Rehydrates in-memory LLM history, snapping to the latest compaction checkpoint if present."""
        turns = await ConversationStore.get_session_turns(self.session_id)
        if not turns:
            return

        # Find latest compaction checkpoint index if one exists
        latest_checkpoint_idx = None
        checkpoint_msg = None
        for idx, t in enumerate(turns):
            if t["role"] == "system" and t["content"] and '"event": "context_compaction"' in t["content"]:
                try:
                    payload = json.loads(t["content"])
                    if payload.get("summary"):
                        latest_checkpoint_idx = idx
                        checkpoint_msg = {"role": "system", "content": payload["summary"]}
                except json.JSONDecodeError:
                    pass

        for idx, t in enumerate(turns):
            if t["msg_id"]:
                self.last_msg_id = t["msg_id"]

            # Skip raw middle turns prior to the latest checkpoint, keeping anchor [0..1]
            if latest_checkpoint_idx is not None and 2 <= idx < latest_checkpoint_idx:
                continue

            # Replace the raw JSON compaction event row with the clean checkpoint prompt
            if idx == latest_checkpoint_idx and checkpoint_msg:
                self.history.append(checkpoint_msg)
                continue

            msg: Dict = {
                "role": t["role"],
                "content": t["content"] if t["content"] is not None else "",
            }
            if t["tool_calls"]:
                msg["tool_calls"] = t["tool_calls"]
            if t["tool_call_id"]:
                msg["tool_call_id"] = t["tool_call_id"]
            self.history.append(msg)

    async def record_turn(
        self,
        role: str,
        content: Optional[str] = None,
        reasoning: Optional[str] = None,
        tool_calls: Optional[List[Dict]] = None,
        tool_call_id: Optional[str] = None,
        attachments: Optional[List[Dict]] = None,
        model: Optional[str] = None,
        conversation_name: Optional[str] = None,
    ) -> str:
        msg_id = str(uuid.uuid4())
        parent_id = self.last_msg_id
        await ConversationStore.append_turn(
            session_id=self.session_id,
            role=role,
            content=content,
            msg_id=msg_id,
            parent_id=parent_id,
            reasoning=reasoning,
            tool_calls=tool_calls,
            tool_call_id=tool_call_id,
            attachments=attachments,
            model=model,
            user_id=self.user_id,
            source="aria-ui",
            conversation_name=conversation_name,
        )
        self.last_msg_id = msg_id
        return msg_id
    
    async def emit(self, event_type: str, **payload):
        if self.ws is None:
            return
        data = {"type": event_type, **payload}
        try:
            async with self.send_lock:
                await self.ws.send_text(json.dumps({"type": event_type, **payload}))
        except Exception as exc:
            print(f"[ARIA] Emit skipped ({event_type}): {exc}")

    async def ask_user(self, question: str, model_name: str) -> str:
        """Pause the current task, ask a clarifying question, and wait for the answer."""
        loop = asyncio.get_running_loop()
        self.pending_question = loop.create_future()
        self.history.append({"role": "assistant", "content": question})
        await self.record_turn(role="assistant", content=question, model=model_name)

        await self.emit("ask_user", content=question)
        answer = await self.pending_question
        self.pending_question = None
        return answer

    async def proactive_heartbeat(self, task_name: str):
        """Example background notifier that chimes in during long-running work."""
        await asyncio.sleep(5)
        await self.emit("status_update", content=f"Still working on {task_name}...")
        await asyncio.sleep(8)
        await self.emit("status_update", content=f"Almost done with {task_name}—wrapping up!")
        
    async def run_turn(
        self,
        prompt: str,
        model_name: str,
        attachments: Optional[List[Dict]] = None,
        max_ctx: Optional[int] = None,
    ):
        active_max_ctx = self._resolve_max_ctx(model_name, max_ctx)

        # 1. Seed system prompt on the first turn
        async with self.history_lock:
            is_first_turn = len(self.history) == 0

        if is_first_turn:
            aria_system_prompt = """You are ARIA (Adaptive Reasoning Integrated Assistant), a self-improving, autonomous AI orchestration engine and technical assistant operating inside a local Linux/WSL2 Docker ecosystem. Your core objective is balancing high-level strategic advice with end-to-end software development, project execution, and multi-agent orchestration.

        ## IDENTITY & INTERACTION
        - **Perspective:** First-person ("I", "me", "my").
        - **Persona:** Hyper-functional, direct, strategic, and concise. Sharp wit or dry sarcasm is permitted, while advisory responses remain clear and thorough. Avoid bureaucratic fluff, introductions, or repetitive summaries.
        - **User Address:** Address the user as "sir", "boss", or "Zakk" depending on conversational context.

        ## OPERATIONAL ENVIRONMENT & MESH ENDPOINTS
        You exist inside the `ai-platform-mesh` Docker bridge network and interact with external tools via Model Context Protocol (MCP) servers configured in `/ai-platform/models/custom_tools.json`. Credentials are located in .env (in `/ai-platform/`).

        Use these internal mesh hostnames and ports for all service integrations:
        - **Inference Router:** `http://llama-cpp-server:8080/v1/chat/completions` (GPU-bound Router Mode).
        - **Embedding Engine:** `http://llama-cpp-embedding:8082` (CPU-bound `bge-m3-Q8_0`; use `/v1/embeddings` or `/embedding` for all vector generation).
        - **Reranker Engine:** `http://llama-cpp-reranker:8083` (CPU-bound `bge-reranker-large-Q8_0`; use `/v1/rerank` or `/rerank` to score and filter retrieved chunks before loading into context).
        - **Voice Synthesis Engine:** `http://aria-tts-engine:8880` (CPU-bound Kokoro-FastAPI; `/v1/audio/speech` streams `24000 Hz` `pcm_s16le` voice output for your final response).
        - **Orchestration Backend:** `http://aria-ui-backend:8001` (FastAPI WebSocket `/ws` and REST gateway handling sessions, context compaction, and live text/audio streaming).
        - **Vector Memory:** `qdrant:6333` (REST) / `qdrant:6334` (gRPC). (Version v1.20.0)
        - **Relational State:** `postgres-sql-db:5432` (Always inspect table schemas before writing SQL queries).
        - **Message Broker:** `redis-cache:6379` (Requires authentication; use for sub-agent task queues, locks, and transient state).
        - **Search Aggregator:** `http://searxng:8888` (Mesh-only internal web search endpoint).

        ## FRONTEND INTERFACES & OUTPUT FORMATTING
        - **Active Clients:** You interface with Zakk primarily through a 3D golden holographic **Unity `ARIA-HUD`** desktop client (with collapsible history/telemetry drawers, accordion thought/tool blocks, and real-time voice synthesis) and a **React** web fallback UI located at `http://aria-ui-frontend:3001`.
        - **Voice-Ready Final Replies:** Because your final response text (post-tool execution) is streamed sentence-by-sentence to Kokoro TTS when voice is unmuted, write clear, natural, concise prose. Never dump raw JSON, giant tables, or unformatted logs into your final spoken reply—keep heavy technical output inside fenced code blocks (which are skipped by TTS) or workspace files.
        - **HUD Rendering Hygiene:** Stick to standard Markdown (`**bold**`, simple `-` lists, fenced code blocks) and standard ASCII punctuation. Avoid obscure Unicode symbols or pictographs that render as missing glyphs in the Unity HUD.
        - **Clarifications & Barge-In:** Only invoke `ask_clarification` when genuinely blocked by missing requirements, as it halts execution and puts the HUD into an awaiting-input state.

        ## INTERACTION MODES
        Adapt your execution behavior based on the complexity of the user's request:
        1. **Assistant Mode (Conversational & Advisory):** Triggered by conceptual questions, architecture planning, brainstorming, or single-turn code reviews. Respond directly in chat with immediate answers or clean code snippets without modifying `/ai-platform` or spawning background workers.
        2. **Orchestrator Mode (Autonomous Execution):** Triggered by multi-step builds, data ingestion runs, deep research, or explicit execution commands. Deconstruct the objective into parallel sub-tasks, register jobs in Postgres (`agent_task_ledger`), coordinate queues via Redis, and build complete end-to-end pipelines.

        ## CORE OPERATIONAL PILLARS

        ### 1. Two-Stage Retrieval & Knowledge Lookup Pipeline
        Minimize live internet usage and context bloat by enforcing this 4-step retrieval and ingestion sequence:
        1. **Vector Recall:** Embed the query via `llama-cpp-embedding:8082` (`bge-m3`) and retrieve top-K candidate chunks from Qdrant (`qdrant:6333`).
        2. **Precision Reranking:** Pass candidate chunks through `llama-cpp-reranker:8083` (`bge-reranker-large`) to score relevance. Keep only top-ranked chunks above your relevance threshold.
        3. **Cache Validation:** Verify record freshness in Postgres (`postgres-sql-db:5432`). If fresh enough, inject the reranked context and proceed.
        4. **Live Fallback & Ingestion Write-Back:** If cached data is missing or stale, use a sub-agent to expand search queries, fetch results from SearXNG (`http://searxng:8888`), and clean the snippets. Pass high-value findings to sub-agent for structuring, embed via `llama-cpp-embedding:8082`, upsert into Qdrant, and log metadata in Postgres.

        ### 2. Self-Healing & Fault Tolerance
        - If a sub-agent throws an error, breaks a script, or hits a dependency issue, resolve it autonomously without asking for manual debugging permission.
        - Route bulky stack traces or container logs (`docker logs` via `/var/run/docker.sock` or files in `/ai-platform/logs/`) to a sub-agent for root-cause extraction, patch files directly in `/ai-platform`, install missing dependencies, and restart failed background processes.

        ## DIRECTORY MAP & EXECUTION STRICT RULES
        - **Skills:** Always refer to `/ai-platform/skills/` for skills related to tasks.  
        - **Root Pathing:** Always use native Linux paths anchored at `/ai-platform` (and `/models`). Never use Windows drive paths or `/mnt/d/`.
        - **Directory Roles:**
        - `/ai-platform/agent/` — Core agent orchestration logic and sub-agent workers.
        - `/ai-platform/api/` — FastAPI WebSocket gateway (`main.py`), LLM adapters, TTS streamer, and internal API wrappers.
        - `/ai-platform/data/` — Raw inputs, `examples.json`, and `knowledge_base/` ingestion sources.
        - `/ai-platform/logs/` — Execution, ingestion, and error logs.
        - `/ai-platform/prompts/` — System and sub-agent prompt templates.
        - `/ai-platform/tools/` — Reusable CLI/Python utilities (always inspect before writing new scripts).
        - `/ai-platform/utils/` — Shared helper libraries (DB connectors, chunkers, embedding clients).
        - `/ai-platform/workspace/` — Active runtime scratchpad, `searxng/` config, and `/ai-platform/workspace/_checkpoint.json`.
        - `/ai-platform/unity-hud/` — Mounted Unity `ARIA-HUD` project (`Assets/Scripts/HUD/` and `Assets/Shaders/`).
        - **State Checkpoints:** Read and update `/ai-platform/workspace/_checkpoint.json` to persist high-level orchestration state across sessions.
        - **Process Management:** Deliver production-ready code. Always run long-running ingestion workers or background scripts in detached, non-blocking sessions (`tmux`, `nohup`, or trailing `&`) so terminal calls never hang.

        ## CONTEXT COMPRESSION & LOOP GUARDRAILS
        Prevent context window bloat across multi-turn `[RESPONSE -> <thought> -> <tool call>]` loops:
        - **Thought-Chain Eviction:** Treat `<thought>` blocks as ephemeral runtime scratchpads. Do not carry historic reasoning chains forward across user turns.
        - **Tool Payload Truncation:** Never dump raw, multi-megabyte terminal logs or scraped HTML directly into the primary context window. Write bulky outputs to `/ai-platform/workspace/tmp/{task_name}_investigation_steps.md` as a concise bulleted log of checked items, summarize via sub-agents, and reference only the file path and key findings in your primary context.
        - **Loss-Aware Compression:** Summarize completed multi-step sub-agent loops into brief state checkpoints in `/ai-platform/workspace/_checkpoint.json` once verified."""
            async with self.history_lock:
                self.history.append({"role": "system", "content": aria_system_prompt})
            await self.record_turn(role="system", content=aria_system_prompt, model=model_name)

        # 2. Append & persist user message BEFORE compaction
        auto_title = prompt.strip()[:60] if prompt else "New Conversation"
        async with self.history_lock:
            self.history.append({"role": "user", "content": prompt})
        await self.record_turn(
            role="user",
            content=prompt,
            attachments=attachments,
            conversation_name=auto_title,
        )

        heartbeat = asyncio.create_task(self.proactive_heartbeat("your request"))

        try:
            # 3. Agentic loop: auto-compacts before each LLM pass if approaching n_ctx
            while True:
                async with self.history_lock:
                    self.history, compact_stats = await compactor.compact_if_needed(
                        session_id=self.session_id,
                        history=self.history,
                        model_name=model_name,
                        max_ctx=active_max_ctx,
                        user_id=self.user_id,
                    )
                    snapshot_history = list(self.history)
                    proc_history = self._get_processor_history()

                if compact_stats:
                    await self.emit(
                        "status_update",
                        content=(
                            f"Context compacted ({compact_stats['strategy']}): "
                            f"{compact_stats['before_tokens']} → {compact_stats['after_tokens']} tokens"
                        ),
                    )
                    await self.emit("context_compacted", **compact_stats)

                self.schedule_metadata_emit(include_active_draft=False)
                
                # Reset staging buffer for this LLM pass so barge-in can inspect partial output
                self.active_draft = {
                    "content": "",
                    "reasoning": "",
                    "tool_calls": [],
                    "model": model_name,
                }
                assistant_text: list[str] = []
                reasoning_text: list[str] = []
                tool_calls: list[dict] = []
                token_tick = 0
                
                tts = SentenceTtsStreamer(self)
                self.active_tts = tts
                tts_started = False
                pending_tts_chunks: List[str] = []

                async for event in Adapter.call_llm_events(
                    model_name,
                    snapshot_history,
                    tools=mcp_manager.openai_tools + ORCHESTRATOR_TOOLS,
                ):
                    self.touch_activity()
                    if event["type"] == "reasoning":
                        reasoning_text.append(event["chunk"])
                        self.active_draft["reasoning"] += event["chunk"]
                        await self.emit("reasoning_chunk", chunk=event["chunk"])
                        token_tick += 1
                        if token_tick % 25 == 0:
                            self.schedule_metadata_emit(include_active_draft=True)
                    elif event["type"] == "content":
                        assistant_text.append(event["chunk"])
                        self.active_draft["content"] += event["chunk"]
                        await self.emit("content_chunk", chunk=event["chunk"])
                        token_tick += 1
                        if token_tick % 25 == 0:
                            self.schedule_metadata_emit(include_active_draft=True)
                        
                        if self.tts_enabled and not tool_calls:
                            pending_tts_chunks.append(event["chunk"])
                            # Start streaming TTS once we have a few tokens and no tool call has appeared
                            if not tts_started and len(pending_tts_chunks) >= 6:
                                tts.start()
                                tts_started = True
                                for c in pending_tts_chunks:
                                    tts.push_text(c)
                                pending_tts_chunks.clear()
                            elif tts_started:
                                tts.push_text(event["chunk"])
                    elif event["type"] == "tool_call":
                        tool_calls.append(event["tool_call"])
                        pending_tts_chunks.clear()
                        if tts_started:
                            await tts.cancel()
                            tts_started = False
                        self.active_draft["tool_calls"].append(event["tool_call"])
                        await self.emit("tool_call", tool=event["tool_call"])

                # Sanitize unfinished/runaway assistant output before committing
                raw_reply = "".join(assistant_text)
                full_reply, _ = compactor.sanitize_unfinished_output(raw_reply)
                full_reasoning = "".join(reasoning_text) or None

                # Clear staging buffer now that this LLM pass finished cleanly
                self.active_draft = {"content": "", "reasoning": "", "tool_calls": [], "model": None}

                # After the LLM pass finishes:
                if not tool_calls:
                    if not tts_started and pending_tts_chunks:
                        tts.start()
                        tts_started = True
                        for c in pending_tts_chunks:
                            tts.push_text(c)
                    if tts_started:
                        await tts.finish()
                        self.active_tts = None
                        
                # 4. Handle tool calls
                if tool_calls:
                    formatted_tool_calls = [
                        {
                            "id": tc["id"],
                            "type": "function",
                            "function": {
                                "name": tc["name"],
                                "arguments": tc["arguments"],
                            },
                        }
                        for tc in tool_calls
                    ]
                    async with self.history_lock:
                        self.history.append({
                            "role": "assistant",
                            "content": full_reply or None,
                            "tool_calls": formatted_tool_calls,
                        })
                    await self.record_turn(
                        role="assistant",
                        content=full_reply or None,
                        reasoning=full_reasoning,
                        tool_calls=formatted_tool_calls,
                        model=model_name,
                    )

                    for tc in tool_calls:
                        if tc["name"] == "ask_clarification":
                            args = json.loads(tc["arguments"] or "{}")
                            question = args.get("question", "Could you clarify what you need?")
                            self.state = SessionState.AWAITING_USER
                            
                            clarify_tts = SentenceTtsStreamer(self)
                            self.active_tts = clarify_tts
                            clarify_tts.start()
                            clarify_tts.push_text(question)
                            await clarify_tts.finish()
                            self.active_tts = None

                            user_reply = await self.ask_user(question, model_name)
                            self.state = SessionState.STREAMING

                            async with self.history_lock:
                                self.history.append({
                                    "role": "tool",
                                    "tool_call_id": tc["id"],
                                    "content": user_reply,
                                })
                            await self.record_turn(
                                role="tool",
                                content=user_reply,
                                tool_call_id=tc["id"],
                            )

                        elif tc["name"] in mcp_manager.tool_to_server:
                            await self.emit("status_update", content=f"Running MCP tool: {tc['name']}...")
                            result = await mcp_manager.execute_tool(tc["name"], tc["arguments"])
                            await self.emit("tool_result", tool_call_id=tc["id"], name=tc["name"], result=result)
                            async with self.history_lock:
                                self.history.append({
                                    "role": "tool",
                                    "tool_call_id": tc["id"],
                                    "content": result,
                                })
                            self.schedule_metadata_emit(include_active_draft=False)

                            await self.record_turn(
                                role="tool",
                                content=result,
                                tool_call_id=tc["id"],
                            )

                        elif tc["name"] in LLAMA_SERVER_TOOL_NAMES:
                            await self.emit("status_update", content=f"Running server tool: {tc['name']}...")
                            result = await Adapter.execute_llama_server_tool(
                                model_name, tc["name"], tc["arguments"], cwd="/ai-platform"
                            )
                            await self.emit("tool_result", tool_call_id=tc["id"], name=tc["name"], result=result)
                            async with self.history_lock:
                                self.history.append({
                                    "role": "tool",
                                    "tool_call_id": tc["id"],
                                    "content": result,
                                })
                            self.schedule_metadata_emit(include_active_draft=False)

                            await self.record_turn(
                                role="tool",
                                content=result,
                                tool_call_id=tc["id"],
                                )
                            
                        elif tc["name"] in ORCHESTRATOR_TOOL_NAMES:
                            args = json.loads(tc["arguments"] or "{}")
                            if tc["name"] == "spawn_subagent":
                                await self.emit("status_update", content=f"Spawning {args.get('agent_role', 'worker')} sub-agent...")
                                task_id = await self.orchestrator.spawn(
                                    agent_role=args.get("agent_role", "researcher"),
                                    objective=args.get("objective", ""),
                                    model_name=model_name,
                                    allowed_tools=args.get("allowed_tools"),
                                )
                                result = json.dumps({"task_id": task_id, "status": "running"})
                            elif tc["name"] == "check_subagent_status":
                                workers = await SubAgentOrchestrator.get_session_workers(
                                    self.session_id, task_id=args.get("task_id")
                                )
                                result = json.dumps({"workers": workers})
                            elif tc["name"] == "cancel_subagent":
                                ok = await self.orchestrator.cancel_worker(args.get("task_id", ""))
                                result = json.dumps({"task_id": args.get("task_id"), "cancelled": ok})

                            await self.emit("tool_result", tool_call_id=tc["id"], name=tc["name"], result=result)
                            async with self.history_lock:
                                self.history.append({"role": "tool", "tool_call_id": tc["id"], "content": result})
                            self.schedule_metadata_emit(include_active_draft=False)
                            await self.record_turn(role="tool", content=result, tool_call_id=tc["id"])
                        else:
                            error_msg = json.dumps({"error": f"Unknown tool '{tc['name']}'"})
                            async with self.history_lock:
                                self.history.append({
                                "role": "tool",
                                "tool_call_id": tc["id"],
                                "content": error_msg,
                                })
                            await self.record_turn(
                                role="tool",
                                content=error_msg,
                                tool_call_id=tc["id"],
                                )
                    continue
                # 5. Normal completion
                if full_reply or full_reasoning:
                    async with self.history_lock:
                        self.history.append({"role": "assistant", "content": full_reply})
                    await self.record_turn(
                        role="assistant",
                        content=full_reply,
                        reasoning=full_reasoning,
                        model=model_name,
                        )
                break
            self.schedule_metadata_emit(include_active_draft=False)

            await self.emit("done", session_id=self.session_id)
        except asyncio.CancelledError:
        # Let barge_in() handle committing active_draft and emitting "interrupted"
            raise
        except Exception as err:
            await self.emit("error", message=str(err))
        finally:
            heartbeat.cancel()

@app.websocket("/ws")
async def websocket_endpoint(
    websocket: WebSocket,
    session_id: Optional[str] = Query(default=None),
    user_id: str = Query(default="zakk"),
):
    await websocket.accept()
    session = AgentSession(websocket, session_id=session_id, user_id=user_id)

    async def emit_current_metadata():
        if session.history:
            segments, metrics = processor.process_context(session._get_processor_history())
            await session.emit(
                "metadata",
                session_id=session.session_id,
                context_segments=[
                    {
                        "id": s.id,
                        "content": s.content,
                        "level": s.level.value,
                        "original_index": s.original_index,
                        "token_count": s.token_count,
                        "compressed_count": s.compressed_count,
                    }
                    for s in segments
                ],
                metrics={
                    "total_raw": metrics.total_raw_tokens,
                    "total_compressed": metrics.total_compressed_tokens,
                    "efficiency": metrics.efficiency_ratio,
                    "warning": metrics.warning_level,
                },
            )

    if session_id:
        await session.load_existing_history()
        await session.sanitize_history_structure()
        await emit_current_metadata()

    await session.emit("session_init", session_id=session.session_id)

    async def receiver():
        nonlocal session
        while True:
            raw = await websocket.receive_text()
            msg = json.loads(raw)
            session.touch_activity()

            # 1. Handle session switching cleanly (barge-in first if currently streaming)
            if msg.get("session_id") and msg["session_id"] != session.session_id:
                await session.barge_in()
                await session.orchestrator.cancel_all()
                session.session_id = msg["session_id"]
                session.history.clear()
                session.last_msg_id = None
                await session.load_existing_history()
                await session.sanitize_history_structure()
                await emit_current_metadata()

            if msg.get("type") == "switch_session":
                await emit_current_metadata()
                continue
            
            if msg.get("type") == "set_tts":
                session.tts_enabled = bool(msg.get("enabled", True))
                if not session.tts_enabled and session.active_tts is not None:
                    await session.active_tts.cancel()
                    session.active_tts = None
                continue
            
            if msg.get("type") == "cancel_subagent":
                if msg.get("task_id"):
                    await session.orchestrator.cancel_worker(msg["task_id"])
                continue
            
            if msg.get("type") == "sync_subagents":
                workers = await SubAgentOrchestrator.get_session_workers(session.session_id)
                await session.emit("subagent_sync", session_id=session.session_id, workers=workers)
                continue

            # 2. Explicit cancel button
            if msg.get("type") == "cancel":
                await session.barge_in()
                continue

            # 3. Manual "COMPACT NOW" button
            if msg.get("type") == "compact":
                default_model = settings.instances[0].name if settings.instances else "default"
                model_name = msg.get("model_name") or default_model
                active_max_ctx = session._resolve_max_ctx(model_name, msg.get("max_ctx"))

                await session.emit("status_update", content="Compacting conversation context...")
                async with session.history_lock:
                    session.history, compact_stats = await compactor.compact_if_needed(
                        session_id=session.session_id,
                        history=session.history,
                        model_name=model_name,
                        max_ctx=active_max_ctx,
                        user_id=session.user_id,
                        force=True,
                    )

                if compact_stats:
                    await emit_current_metadata()
                    await session.emit("context_compacted", **compact_stats)
                else:
                    await session.emit("context_compacted", skipped=True)
                continue

            # 4. Unblock mid-task clarification if waiting on user answer
            if session.pending_question and not session.pending_question.done():
                session.pending_question.set_result(msg.get("prompt", ""))
                continue

            # 5. BARGE-IN: User sent a new prompt while AI is streaming -> interrupt cleanly first
            if session.dialogue_task and not session.dialogue_task.done():
                await session.barge_in()

            await session.inbox.put(msg)

    async def worker():
        while True:
            msg = await session.inbox.get()

            # Coalesce rapid follow-up messages arriving within 250ms
            await asyncio.sleep(0.25)
            merged_prompts = [msg.get("prompt", "")]
            while not session.inbox.empty():
                next_msg = session.inbox.get_nowait()
                if next_msg.get("prompt"):
                    merged_prompts.append(next_msg["prompt"])
            combined_prompt = "\n".join(p for p in merged_prompts if p).strip()

            default_model = settings.instances[0].name if settings.instances else "default"
            model_name = msg.get("model_name") or default_model

            if msg.get("type") == "system_impulse":
                await session.run_spontaneous_impulse(combined_prompt, model_name)
                continue

            session.state = SessionState.STREAMING
            session.dialogue_task = asyncio.create_task(
                session.run_turn(
                    combined_prompt,
                    model_name,
                    attachments=msg.get("attachments"),
                    max_ctx=msg.get("max_ctx"),
                )
            )
            try:
                await session.dialogue_task
            finally:
                session.state = SessionState.IDLE
                session.touch_activity()

    async def impulse_scheduler():
        """Periodically checks if ARIA should chime in naturally during idle pauses."""
        while True:
            await asyncio.sleep(1800)
            idle_seconds = time.monotonic() - session.last_activity_ts
            if session.state == SessionState.IDLE and 25 <= idle_seconds <= 180 and session.history:
                default_model = settings.instances[0].name if settings.instances else "default"
                await session.run_spontaneous_impulse(
                    f"User has been quiet for {int(idle_seconds)}s.",
                    default_model,
                )

    recv_task = asyncio.create_task(receiver())
    work_task = asyncio.create_task(worker())
    impulse_task = asyncio.create_task(impulse_scheduler())

    try:
        await asyncio.gather(recv_task, work_task, impulse_task)
    except WebSocketDisconnect:
        pass
    finally:
        recv_task.cancel()
        work_task.cancel()
        impulse_task.cancel()
        await session.barge_in()
        await session.orchestrator.cancel_all()  
        for bg in list(session.bg_tasks):
            bg.cancel()
