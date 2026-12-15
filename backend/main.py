import asyncio
import base64
import json
import os
import re
import time
import uuid
import sys
from contextlib import asynccontextmanager
from enum import Enum
from pathlib import Path
from typing import Dict, List, Optional

import httpx
import websockets
from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from starlette.websockets import WebSocketState

from adapters.adapter import Adapter
from agent.orchestrator import SubAgentOrchestrator
from config import settings
from core.compactor import ContextCompactor
from core.conversation_store import ConversationStore
from core.database import db
from mcp_manager import MCPToolManager
from metrics_router import router as metrics_router
from processor.processor import ContextProcessor
from upload_router import router as upload_router

_TOOLS_DIR = Path("/ai-platform/tools")
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from tools.knowledge_memory import index_agent_turn

# Caps concurrent bge-m3 embedding requests to avoid saturating CPU threads on port 8082
_QDRANT_INDEX_SEM = asyncio.Semaphore(2)

SYSTEM_PROMPT_PATH = Path("/ai-platform/prompts/SYSTEM_PROMPT.md")

TTS_BASE_URL = os.getenv("TTS_BASE_URL", "http://aria-tts-engine:8880")
TTS_VOICE = os.getenv("TTS_VOICE", "bf_isabella")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_MARKDOWN_CLEAN_RE = re.compile(r"[*`#_~>|]+")

compactor = ContextCompactor(default_max_ctx=131072)
mcp_manager = MCPToolManager()

@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.connect()
    await SubAgentOrchestrator.ensure_schema()
    await mcp_manager.startup()
    SubAgentOrchestrator.register_with_mcp(mcp_manager)
    yield
    await mcp_manager.shutdown()
    await db.disconnect()

app = FastAPI(lifespan=lifespan)

# Allow the frontend to connect
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"],)
app.include_router(metrics_router)
app.include_router(upload_router)

# Initialize the processor
processor = ContextProcessor(max_tokens=131072)

def load_aria_system_prompt() -> str:
    if SYSTEM_PROMPT_PATH.exists():
        return SYSTEM_PROMPT_PATH.read_text(encoding="utf-8").strip()
    return "You are ARIA, an autonomous AI orchestration engine running in /ai-platform"

@app.get("/health")
async def health_check():
    return {"status": "ok", "message": "Backend is running"}

@app.get("/models")
async def list_models():
    return [{"name": m.name, "id": m.model_id} for m in settings.instances]

@app.get("/conversations")
async def list_conversations(user_id: str = "zakk", limit: int = 20):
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
        self._queue.put_nowait(None)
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
        text = re.sub(r"```[\s\S]*?```", " code block omitted. ", text)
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
                            "response_format": "pcm",
                            "speed": 1.05,
                        },
                    ) as resp:
                        resp.raise_for_status()
                        async for pcm_bytes in resp.aiter_bytes(chunk_size=8192):
                            if self._cancelled:
                                break
                            if not pcm_bytes:
                                continue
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
    def __init__(self, websocket: WebSocket, session_id: Optional[str] = None, user_id: str = "zakk",):
        self.ws = websocket
        self.session_id = session_id or str(uuid.uuid4())
        self.user_id = user_id
        self.state = SessionState.IDLE

        self.history: List[Dict] = []
        self.history_lock = asyncio.Lock()
        self.last_msg_id: Optional[str] = None

        # Concurrency & non-blocking barge-in primitives
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.dialogue_task: Optional[asyncio.Task] = None
        self.bg_tasks: set[asyncio.Task] = set()
        self.pending_question: Optional[asyncio.Future] = None
        self.last_activity_ts: float = time.monotonic()
        self.barge_in_lock = asyncio.Lock()

        # Active stream & realtime reasoning control state
        self.active_completion_id: Optional[str] = None
        self.active_model_name: Optional[str] = None
        self.active_draft: Dict = {"content": "", "reasoning": "", "tool_calls": [], "model": None,}
        self.active_tts: Optional[SentenceTtsStreamer] = None
        self.tts_enabled: bool = True
        self.send_lock = asyncio.Lock()
        self._meta_task: Optional[asyncio.Task] = None

        self.orchestrator = SubAgentOrchestrator(self, mcp_manager)
    
    def schedule_metadata_emit(self, include_active_draft: bool = True):
        if getattr(self, "_meta_task", None) and not self._meta_task.done():
            return

        snapshot = self._get_processor_history()
        if include_active_draft:
            draft_text = self.active_draft.get("content", "")
            draft_reasoning = self.active_draft.get("reasoning", "")
            combined_draft = f"{draft_reasoning}\n{draft_text}".strip()
            if combined_draft:
                snapshot.append({"role": "assistant", "content": combined_draft})

        async def _compute_and_emit():
            try:
                segments, metrics = await asyncio.to_thread(
                    processor.process_context, snapshot
                )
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
        async with self.history_lock:
            if not self.history:
                return

            repaired: List[Dict] = []
            i = 0
            while i < len(self.history):
                msg = self.history[i]

                if (
                    msg["role"] == "user"
                    and repaired
                    and repaired[-1]["role"] == "user"
                    and isinstance(msg.get("content"), str)
                    and isinstance(repaired[-1].get("content"), str)
                ):
                    repaired[-1]["content"] = (
                        f"{repaired[-1]['content']}\n{msg['content']}".strip()
                    )
                    i += 1
                    continue

                repaired.append(msg)

                if msg["role"] == "assistant" and msg.get("tool_calls"):
                    expected_ids = {tc["id"] for tc in msg["tool_calls"]}
                    seen_ids = set()
                    j = i + 1
                    while (
                        j < len(self.history)
                        and self.history[j]["role"] == "tool"
                    ):
                        seen_ids.add(self.history[j].get("tool_call_id"))
                        j += 1

                    missing_ids = expected_ids - seen_ids
                    for mid in missing_ids:
                        repaired.append(
                            {
                                "role": "tool",
                                "tool_call_id": mid,
                                "content": json.dumps(
                                    {"status": "interrupted_by_user"}
                                ),
                            }
                        )

                i += 1

            self.history = repaired

    async def commit_interrupted_draft(self):
        raw_text = self.active_draft.get("content", "").strip()
        raw_reasoning = self.active_draft.get("reasoning", "").strip() or None
        model_name = self.active_draft.get("model")

        self.active_draft = {
            "content": "",
            "reasoning": "",
            "tool_calls": [],
            "model": None,
        }

        has_useful_text = len(raw_text) >= 40
        has_useful_reasoning = (
            raw_reasoning is not None and len(raw_reasoning) >= 80
        )

        if not has_useful_text and not has_useful_reasoning:
            return

        if has_useful_text:
            cleaned_text, _ = compactor.sanitize_unfinished_output(raw_text)
            cleaned_text = (
                cleaned_text.replace(
                    "\n\n[Output trimmed at context boundary — continuing from saved state]",
                    "",
                ).rstrip()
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

    async def end_current_reasoning(self) -> bool:
        """Calls POST /v1/chat/completions/control with reasoning_end on the live stream."""
        if not self.active_completion_id or not self.active_model_name:
            return False
        ok = await Adapter.stop_reasoning(
            self.active_model_name, self.active_completion_id
        )
        if ok:
            await self.emit(
                "status_update",
                content="Reasoning ended early — transitioning to response...",
            )
        return ok

    async def barge_in(self):
        """Immediately halts active foreground generation, TTS playback, and cleans context state."""
        async with self.barge_in_lock:
            try:
                self.state = SessionState.INTERRUPTED
                self.active_completion_id = None

                if self.active_tts is not None:
                    self.active_tts._cancelled = True

                task = self.dialogue_task
                if task and not task.done():
                    task.cancel()
                    try:
                        await asyncio.wait_for(task, timeout=2.0)
                    except (asyncio.CancelledError, asyncio.TimeoutError):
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
        task = asyncio.create_task(coro)
        self.bg_tasks.add(task)
        task.add_done_callback(self.bg_tasks.discard)
        return task

    async def emit(self, msg_type: str, **payload):
        if self.ws.client_state != WebSocketState.CONNECTED:
            return
        async with self.send_lock:
            if self.ws.client_state != WebSocketState.CONNECTED:
                return
            try:
                await self.ws.send_text(
                    json.dumps({"type": msg_type, **payload})
                )
            except Exception:
                pass

    def _get_processor_history(self) -> List[Dict]:
        clean = []
        for m in self.history:
            role = m.get("role", "user")
            content = m.get("content")
            if isinstance(content, list):
                text_parts = [
                    p.get("text", "")
                    for p in content
                    if isinstance(p, dict) and p.get("type") == "text"
                ]
                content = "\n".join(text_parts).strip() or "[Multimodal input]"
            elif content is None:
                content = ""
            clean.append({"role": role, "content": str(content)})
        return clean

    async def emit_metadata(self):
        self.schedule_metadata_emit(include_active_draft=False)

    async def _index_turn_to_qdrant(
        self,
        msg_id: str,
        role: str,
        content: str,
        turn_seq: int,
        reasoning: Optional[str] = None,
        tool_calls: Optional[List[Dict]] = None,
        tool_name: Optional[str] = None,
        model: Optional[str] = None,
    ) -> None:
        """Background worker that embeds and upserts a turn into Qdrant `agent_memory`."""
        try:
            async with _QDRANT_INDEX_SEM:
                await index_agent_turn(
                    msg_id=msg_id,
                    session_id=self.session_id,
                    role=role,
                    content=content,
                    turn_seq=turn_seq,
                    user_id=self.user_id,
                    agent_role="aria_core",
                    model=model,
                    reasoning=reasoning,
                    tool_calls=tool_calls,
                    tool_name=tool_name,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[ARIA] Background Qdrant turn index skipped ({msg_id[:8]}): {exc}")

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
        turn_type: Optional[str] = None,
        tool_name: Optional[str] = None,
    ) -> str:
        msg_id = str(uuid.uuid4())
        parent_id = self.last_msg_id
        try:
            turn_seq = await ConversationStore.append_turn(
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

            # Fire-and-forget episodic indexing for user, assistant, and tool turns
            if role in ("user", "assistant", "tool") and (content or tool_calls):
                self.spawn_background_task(
                    self._index_turn_to_qdrant(
                        msg_id=msg_id,
                        role=role,
                        content=content or "",
                        turn_seq=turn_seq if isinstance(turn_seq, int) else len(self.history),
                        reasoning=reasoning,
                        tool_calls=tool_calls,
                        tool_name=tool_name,
                        model=model,
                    ),
                    label=f"qdrant-index:{msg_id[:8]}",
                )
        except Exception as exc:
            print(f"[ARIA] Failed to persist turn: {exc}")
        return msg_id
      
    async def enqueue_event(self, event: Dict):
        await self.inbox.put(event)
              
    async def run_spontaneous_impulse(self, trigger_reason: str, model_name: str):
        """
        Evaluates whether ARIA should chime in spontaneously.
        If the model outputs <SILENCE>, nothing is emitted or saved to history.
        """
        if self.state != SessionState.IDLE or not self.history:
            return
        
        async with self.history_lock:
            sys_prompt = load_aria_system_prompt()
            non_sys = [m for m in self.history if m.get("role") != "system"]
            probe_history = [{"role": "system", "content": sys_prompt}] + non_sys + [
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
        
    async def run_turn(self, model_name: str):
        self.state = SessionState.STREAMING
        self.active_model_name = model_name
        self.active_completion_id = None
        orch_token = self.orchestrator.bind_context()
        max_passes = 25

        try:
            for _ in range(max_passes):
                slot_ctx_limit = await Adapter.get_slot_ctx_size(model_name)
                
                async with self.history_lock:
                    sys_prompt = load_aria_system_prompt()
                    self.history, compact_stats = await compactor.compact_if_needed(
                        session_id=self.session_id,
                        history=self.history,
                        model_name=model_name,
                        max_ctx=slot_ctx_limit,
                        user_id=self.user_id,
                    )
                    non_sys = [m for m in self.history if m.get("role") != "system"]
                    self.history = [{"role": "system", "content": sys_prompt}] + non_sys
                    messages_snapshot = list(self.history)

                    if not self.history or self.history[0].get("role") != "system":
                        self.history.insert(0, {"role": "system", "content": sys_prompt})
                        await self.record_turn(
                            role="system", content=sys_prompt, model=model_name
                            )
                    else:
                        self.history[0]["content"] = sys_prompt
                    
                if compact_stats:
                    await self.emit(
                        "status_update",
                        content=(
                            f"Context compacted ({compact_stats['strategy']}): "
                            f"{compact_stats['before_tokens']} -> {compact_stats['after_tokens']} tokens"
                        ),
                    )
                    await self.emit("context_compacted", **compact_stats)

                self.schedule_metadata_emit(include_active_draft=False)

                self.active_draft = {
                    "content": "",
                    "reasoning": "",
                    "tool_calls": [],
                    "model": model_name,
                }

                tts = SentenceTtsStreamer(self)
                self.active_tts = tts
                tts_started = False
                pending_tts_chunks: List[str] = []


                assistant_chunks: List[str] = []
                reasoning_chunks: List[str] = []
                tool_calls: List[Dict] = []
                token_tick = 0

                async for event in Adapter.call_llm_events(
                    model_name=model_name,
                    messages=messages_snapshot,
                    tools=mcp_manager.openai_tools,
                    reasoning_control=True,
                ):
                    self.touch_activity()
                    ev_type = event.get("type")

                    if ev_type == "stream_started":
                        self.active_completion_id = event.get("completion_id")

                    elif ev_type == "reasoning":
                        chunk = event.get("chunk", "")
                        reasoning_chunks.append(chunk)
                        self.active_draft["reasoning"] += chunk
                        await self.emit("reasoning_chunk", chunk=chunk)
                        token_tick += 1
                        if token_tick % 25 == 0:
                            self.schedule_metadata_emit(include_active_draft=True)

                    elif ev_type == "content":
                        chunk = event.get("chunk", "")
                        assistant_chunks.append(chunk)
                        self.active_draft["content"] += chunk
                        await self.emit("content_chunk", chunk=chunk)
                        token_tick += 1
                        if token_tick % 25 == 0:
                            self.schedule_metadata_emit(include_active_draft=True)

                            
                        if self.tts_enabled and not tool_calls:
                            pending_tts_chunks.append(chunk)
                            if not tts_started and len(pending_tts_chunks) >= 6:
                                tts.start()
                                tts_started = True
                                for c in pending_tts_chunks:
                                    tts.push_text(c)
                                pending_tts_chunks.clear()
                            elif tts_started:
                                tts.push_text(chunk)

                    elif ev_type == "tool_call":
                        tc = event["tool_call"]
                        tool_calls.append(tc)
                        pending_tts_chunks.clear()
                        if tts_started:
                            await tts.cancel()
                            tts_started = False
                        self.active_draft["tool_calls"].append(tc)
                        await self.emit("tool_call", tool=tc)

                    elif ev_type == "timings":
                        await self.emit(
                            "timings",
                            timings=event.get("timings", {}),
                            total_context_tokens=event.get("total_context_tokens", 0),
                            max_slot_tokens=slot_ctx_limit,
                        )

                self.active_completion_id = None
                
                raw_reply = "".join(assistant_chunks)
                full_reply, _ = compactor.sanitize_unfinished_output(raw_reply)
                full_reasoning = "".join(reasoning_chunks) or None

                if tts is not None:
                    await tts.finish()
                    self.active_tts = None

                self.active_draft = {
                    "content": "",
                    "reasoning": "",
                    "tool_calls": [],
                    "model": None,
                }

                # Final response pass (no tool calls)
                if not tool_calls:
                    if self.tts_enabled:
                        if not tts_started and pending_tts_chunks:
                            tts.start()
                            tts_started = True
                            for c in pending_tts_chunks:
                                tts.push_text(c)
                        if tts_started:
                            await tts.finish()
                    self.active_tts = None

                    if full_reply or full_reasoning:
                        async with self.history_lock:
                            self.history.append(
                                {"role": "assistant", "content": full_reply}
                            )
                        await self.record_turn(
                            role="assistant",
                            content=full_reply,
                            reasoning=full_reasoning,
                            model=model_name,
                        )
                    self.schedule_metadata_emit(include_active_draft=False)
                    break
                
                # Tool execution pass
                self.active_tts = None
                formatted_tcs = [
                    {
                        "id": tc.get("id") or f"call_{uuid.uuid4().hex[:8]}",
                        "type": "function",
                        "function": {
                            "name": tc["name"],
                            "arguments": tc["arguments"],
                        },
                    }
                    for tc in tool_calls
                ]

                async with self.history_lock:
                    self.history.append(
                        {
                            "role": "assistant",
                            "content": full_reply or None,
                            "tool_calls": formatted_tcs,
                        }
                    )
                await self.record_turn(
                    role="assistant",
                    content=full_reply or None,
                    reasoning=full_reasoning,
                    tool_calls=formatted_tcs,
                    model=model_name,
                )

                for tc_obj in formatted_tcs:
                    tc_id = tc_obj["id"]
                    t_name = tc_obj["function"]["name"]
                    t_args = tc_obj["function"]["arguments"]

                    if t_name == "ask_clarification":
                        parsed_args = json.loads(t_args or "{}")
                        question = parsed_args.get(
                            "question", "Could you clarify what you need?"
                        )
                        self.state = SessionState.AWAITING_USER

                        if self.tts_enabled:
                            clarify_tts = SentenceTtsStreamer(self)
                            self.active_tts = clarify_tts
                            clarify_tts.start()
                            clarify_tts.push_text(question)
                            await clarify_tts.finish()
                            self.active_tts = None

                        user_reply = await self.ask_user(question, model_name)
                        self.state = SessionState.STREAMING
                        tool_result_str = json.dumps({"user_answer": user_reply})
                    else:
                        await self.emit(
                            "status_update", content=f"Running tool: {t_name}..."
                        )
                        try:
                            tool_result = await mcp_manager.execute_tool(t_name, t_args)
                        except Exception as tool_err:
                            tool_result = json.dumps(
                                {"error": f"Tool '{t_name}' failed: {tool_err}"}
                            )
                        tool_result_str = str(tool_result)

                    await self.emit(
                        "tool_result",
                        tool_call_id=tc_id,
                        name=t_name,
                        result=tool_result_str[:8000],
                    )

                    async with self.history_lock:
                        self.history.append(
                            {
                                "role": "tool",
                                "tool_call_id": tc_id,
                                "name": t_name,
                                "content": tool_result_str,
                            }
                        )
                    await self.record_turn(
                        role="tool",
                        content=tool_result_str,
                        tool_call_id=tc_id,
                        tool_name=t_name,
                    )

                self.schedule_metadata_emit(include_active_draft=False)

        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[ARIA] run_turn error: {exc}")
            await self.emit("error", message=str(exc))
        finally:
            self.active_completion_id = None
            self.orchestrator.reset_context(orch_token)
            if self.state != SessionState.INTERRUPTED:
                self.state = SessionState.IDLE
            await self.emit("done", session_id=self.session_id)

@app.websocket("/ws")
async def websocket_endpoint(
    websocket: WebSocket,
    session_id: Optional[str] = Query(default=None),
    user_id: str = Query(default="zakk"),
):
    await websocket.accept()
    default_model = (settings.instances[0].name if settings.instances else "ARIA-27B-Multimodal")
    session = AgentSession(websocket, session_id=session_id, user_id=user_id)
    
    if session_id:
        await session.load_existing_history()
        await session.sanitize_history_structure()
    
    # Immediately emit session_init so AriaHudFeatureManager unlocks the HUD
    await session.emit("session_init", session_id=session.session_id)
    session.schedule_metadata_emit(include_active_draft=False)
    await session.orchestrator.start_bus_listener()   
    
    async def _switch_session(new_sid: str, req_uid: Optional[str] = None):
        if req_uid:
            session.user_id = req_uid
        if not new_sid or new_sid == session.session_id:
            return
        await session.barge_in()
        await session.orchestrator.cancel_all()
        await session.orchestrator.stop_bus_listener()
        session.session_id = new_sid
        session.last_msg_id = None
        async with session.history_lock:
            session.history.clear()
        session.orchestrator = SubAgentOrchestrator(session, mcp_manager)
        await session.load_existing_history()
        await session.sanitize_history_structure()
        await session.orchestrator.start_bus_listener()
        session.schedule_metadata_emit(include_active_draft=False)

    async def _interrupt_and_enqueue(next_event: Optional[Dict] = None):
        await session.barge_in()
        if next_event is not None:
            await session.enqueue_event(next_event)

    async def receiver():
        try:
            while True:
                raw = await websocket.receive_text()
                print(f"[ARIA WS RECV] {raw[:300]}")
                data = json.loads(raw)
                msg_type = data.get("type", "message")
                session.touch_activity()

                if msg_type in ("session_init", "init", "switch_session"):
                    req_sid = data.get("session_id")
                    req_uid = data.get("user_id")
                    if req_sid:
                        await _switch_session(req_sid, req_uid)
                    await session.emit("session_init", session_id=session.session_id)
                    session.schedule_metadata_emit(include_active_draft=False)

                elif msg_type == "set_tts":
                    session.tts_enabled = bool(data.get("enabled", True))
                    if not session.tts_enabled and session.active_tts is not None:
                        asyncio.create_task(session.active_tts.cancel())

                elif msg_type == "end_reasoning":
                    asyncio.create_task(session.end_current_reasoning())

                elif msg_type == "cancel":
                    asyncio.create_task(_interrupt_and_enqueue(None))

                elif msg_type == "compact":
                    model_name = (
                        data.get("model_name") or data.get("model") or default_model
                    )
                    slot_ctx = await Adapter.get_slot_ctx_size(model_name)
                    await session.emit(
                        "status_update", content="Compacting conversation context..."
                    )
                    async with session.history_lock:
                        session.history, compact_stats = await compactor.compact_if_needed(
                            session_id=session.session_id,
                            history=session.history,
                            model_name=model_name,
                            max_ctx=slot_ctx,
                            user_id=session.user_id,
                            force=True,
                        )
                    if compact_stats:
                        await session.emit("context_compacted", **compact_stats)
                    else:
                        await session.emit("context_compacted", skipped=True)
                    session.schedule_metadata_emit(include_active_draft=False)

                elif msg_type == "sync_subagents":
                    workers = await SubAgentOrchestrator.get_session_workers(
                        session.session_id
                    )
                    await session.emit(
                        "subagent_sync",
                        session_id=session.session_id,
                        workers=workers,
                    )

                elif msg_type == "cancel_subagent":
                    task_id = data.get("task_id", "")
                    if task_id:
                        await session.orchestrator.cancel_worker(task_id)

                elif msg_type in ("message", "chat", "user_message"):
                    req_sid = data.get("session_id")
                    if req_sid and req_sid != session.session_id:
                        await _switch_session(req_sid)

                    prompt_text = (
                        data.get("prompt")
                        or data.get("content")
                        or data.get("text")
                        or ""
                    )
                    image_url = (data.get("image_url") or "").strip()
                    file_path = (data.get("file_path") or "").strip()
                    file_name = (data.get("file_name") or "").strip()

                    if not prompt_text and not image_url and not file_path:
                        continue

                    model_name = (
                        data.get("model_name") or data.get("model") or default_model
                    )

                    if (
                        session.pending_question is not None
                        and not session.pending_question.done()
                    ):
                        session.pending_question.set_result(str(prompt_text))
                        continue

                    event = {
                        "type": "user_message",
                        "prompt": prompt_text,
                        "image_url": image_url,
                        "file_path": file_path,
                        "file_name": file_name,
                        "attachments": list(data.get("attachments") or []),
                        "model": model_name,
                    }
                    is_busy = (
                        session.dialogue_task is not None
                        and not session.dialogue_task.done()
                    ) or session.active_tts is not None

                    if is_busy:
                        asyncio.create_task(_interrupt_and_enqueue(event))
                    else:
                        await session.enqueue_event(event)

        except WebSocketDisconnect:
            pass
        except Exception as exc:
            print(f"[ARIA] WebSocket receiver error: {exc}")

    async def worker():
        try:
            while True:
                event = await session.inbox.get()
                print(f"[ARIA WORKER] dequeued event: {event.get('type')}")
                ev_type = event.get("type")
                model_name = event.get("model") or default_model

                if ev_type == "system_impulse":
                    impulse_prompt = (
                        event.get("prompt") or event.get("content") or ""
                    ).strip()
                    if impulse_prompt:
                        await session.run_spontaneous_impulse(impulse_prompt, model_name)
                    continue

                if ev_type == "background_result":
                    bg_text = (
                        event.get("prompt") or event.get("content") or ""
                    ).strip()
                    if not bg_text:
                        continue
                    async with session.history_lock:
                        session.history.append({"role": "user", "content": bg_text})
                    await session.record_turn(role="user", content=bg_text)
                    session.schedule_metadata_emit(include_active_draft=False)

                    if session.dialogue_task and not session.dialogue_task.done():
                        await session.barge_in()
                    session.dialogue_task = asyncio.create_task(
                        session.run_turn(model_name=model_name)
                    )
                    continue

                if ev_type == "user_message":
                    # Coalesce rapid consecutive messages within 150ms
                    await asyncio.sleep(0.15)
                    batch = [event]
                    while not session.inbox.empty():
                        peek = session.inbox.get_nowait()
                        if peek.get("type") != "user_message":
                            session.inbox.put_nowait(peek)
                            break
                        batch.append(peek)

                    merged_prompts: List[str] = []
                    image_blocks: List[Dict] = []
                    file_notes: List[str] = []
                    db_attachments: List[Dict] = []

                    for item in batch:
                        raw_prompt = item.get("prompt")
                        if raw_prompt is None:
                            raw_prompt = item.get("content")

                        if isinstance(raw_prompt, list):
                            for part in raw_prompt:
                                if isinstance(part, dict):
                                    if part.get("type") == "text" and part.get("text"):
                                        merged_prompts.append(str(part["text"]).strip())
                                    elif part.get("type") == "image_url":
                                        image_blocks.append(part)
                        elif isinstance(raw_prompt, str) and raw_prompt.strip():
                                merged_prompts.append(raw_prompt.strip())

                        img_url = (item.get("image_url") or "").strip()
                        f_path = (item.get("file_path") or "").strip()
                        f_name = (item.get("file_name") or "").strip()

                        if img_url:
                            image_blocks.append(
                                {"type": "image_url", "image_url": {"url": img_url}}
                            )
                            if f_name or f_path:
                                file_notes.append(
                                    f"[Image attached: {f_name} | path: {f_path}]"
                                )
                            db_attachments.append(
                                {
                                    "type": "image_url",
                                    "image_url": {"url": img_url},
                                    "filename": f_name,
                                    "file_path": f_path,
                                }
                            )
                        elif f_path:
                            file_notes.append(
                                f"[File attached: {f_name} | path: {f_path}]"
                            )
                            db_attachments.append(
                                {
                                    "type": "file",
                                    "filename": f_name,
                                    "file_path": f_path,
                                }
                            )

                        for att in item.get("attachments") or []:
                            db_attachments.append(att)
                            if (
                                att.get("type") == "image_url"
                                and att.get("image_url", {}).get("url")
                            ):
                                image_blocks.append(
                                    {
                                        "type": "image_url",
                                        "image_url": {
                                            "url": att["image_url"]["url"]
                                        },
                                    }
                                )
                            elif att.get("file_path"):
                                file_notes.append(
                                    f"[File attached: {att.get('filename', '')} | path: {att['file_path']}]"
                                )

                    combined_prompt = "\n".join(merged_prompts).strip()
                    db_text = "\n".join(
                        file_notes + ([combined_prompt] if combined_prompt else [])
                    ).strip()

                    if not db_text and not image_blocks:
                        print("[ARIA WORKER] Empty user_message dropped")
                        continue

                    if image_blocks:
                        llm_content = [
                            {
                                "type": "text",
                                "text": db_text or "Analyze this image.",
                            }
                        ] + image_blocks
                    else:
                        llm_content = db_text

                    async with session.history_lock:
                        is_new_conv = len(session.history) <= 1
                        session.history.append(
                            {"role": "user", "content": llm_content}
                        )

                    auto_title = (
                        (combined_prompt or db_text)[:60] if is_new_conv else None
                    )
                    await session.record_turn(
                        role="user",
                        content=db_text or "",
                        attachments=db_attachments or None,
                        conversation_name=auto_title,
                    )
                    session.schedule_metadata_emit(include_active_draft=False)

                    if session.dialogue_task and not session.dialogue_task.done():
                        await session.barge_in()

                    print(f"[ARIA WORKER] Starting run_turn for model={model_name}")
                    session.dialogue_task = asyncio.create_task(
                        session.run_turn(model_name=model_name)
                    )
        except asyncio.CancelledError:
            raise
        except Exception as loop_exc:
            import traceback
            print(f"[ARIA WORKER ERROR] {loop_exc}")
            traceback.print_exc()
            await session.emit("error", message=str(loop_exc))
        except asyncio.CancelledError:
            pass

    async def impulse_scheduler():
        """Periodically checks if ARIA should chime in naturally during idle pauses."""
        try:
            while True:
                await asyncio.sleep(30)
                idle_seconds = time.monotonic() - session.last_activity_ts
                if (
                    session.state == SessionState.IDLE
                    and 25 <= idle_seconds <= 180
                    and session.history
                ):
                    await session.run_spontaneous_impulse(
                        f"User has been quiet for {int(idle_seconds)}s.",
                        default_model,
                    )
        except asyncio.CancelledError:
            pass

    recv_task = asyncio.create_task(receiver())
    work_task = asyncio.create_task(worker())
    impulse_task = asyncio.create_task(impulse_scheduler())

    try:
        await recv_task
    finally:
        work_task.cancel()
        impulse_task.cancel()
        await session.barge_in()
        await session.orchestrator.cancel_all()
        await session.orchestrator.stop_bus_listener()
        for bg in list(session.bg_tasks):
            bg.cancel()

@app.websocket("/ws/realtime")
async def realtime_audio_proxy(
    ws: WebSocket,
    model: str = Query(default="ARIA-27B-Multimodal"),
    transcription: bool = Query(default=False),
):
    """Bidirectional proxy to llama-cpp-server /v1/realtime for continuous full-duplex audio."""
    await ws.accept()
    target_url = Adapter.get_realtime_ws_url(model, transcription_only=transcription)

    try:
        async with websockets.connect(target_url, max_size=None) as upstream:

            async def client_to_llama():
                try:
                    while True:
                        msg = await ws.receive_text()
                        await upstream.send(msg)
                except WebSocketDisconnect:
                    await upstream.close()

            async def llama_to_client():
                try:
                    async for raw in upstream:
                        if ws.client_state != WebSocketState.CONNECTED:
                            break
                        text_frame = (
                            raw if isinstance(raw, str) else raw.decode("utf-8")
                        )
                        await ws.send_text(text_frame)
                except Exception:
                    pass

            await asyncio.gather(client_to_llama(), llama_to_client())
    except Exception as exc:
        if ws.client_state == WebSocketState.CONNECTED:
            await ws.send_text(
                json.dumps({"type": "error", "error": {"message": str(exc)}})
            )
        await ws.close()
