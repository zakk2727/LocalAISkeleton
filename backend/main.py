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
from dotenv import load_dotenv

import base64
import re
import httpx

from agent.orchestrator import SubAgentOrchestrator
from metrics_router import router as metrics_router
from upload_router import router as upload_router

from pathlib import Path

SYSTEM_PROMPT_PATH = Path("/ai-platform/prompts/SYSTEM_PROMPT.md")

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
processor = ContextProcessor()

def load_aria_system_prompt() -> str:
    if SYSTEM_PROMPT_PATH.exists():
        return SYSTEM_PROMPT_PATH.read_text(encoding="utf-8").strip()
    else:
        SYSTEM_PROMPT = "You are ARIA, an autonomous AI orchestration engine running in /ai-platform"
    return SYSTEM_PROMPT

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
            if t.cancelled():
                return
            exc = t.exception()
            summary = (
                f"Sub-agent '{label}' failed: {exc}"
                if exc
                else f"Sub-agent '{label}' completed with result:\n{t.result()}"
            )
            self.inbox.put_nowait({
                "type": "background_result",
                "prompt": f"[SUBAGENT_RESULT] {summary}",
            })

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
        """Ensures every message passed to ContextProcessor has a clean string 'content' key."""
        normalized: List[Dict[str, str]] = []
        for msg in self.history:
            content = msg.get("content")
            if isinstance(content, list):
                parts = []
                for block in content:
                    if isinstance(block, dict):
                        if block.get("type") == "text":
                            parts.append(block.get("text", ""))
                        elif block.get("type") == "image_url":
                            parts.append("")
                content = "\n".join(p for p in parts if p).strip()
            elif content is None:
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
        
        token = self.orchestrator.bind_context()

        # 1. Seed system prompt on the first turn
        async with self.history_lock:
            is_first_turn = len(self.history) == 0

        if is_first_turn:
            aria_system_prompt = load_aria_system_prompt()
            async with self.history_lock:
                self.history.append({"role": "system", "content": aria_system_prompt})
            await self.record_turn(role="system", content=aria_system_prompt, model=model_name)

        # 2. Append & persist user message BEFORE compaction
        auto_title = prompt.strip()[:60] if prompt else "New Conversation"
        image_blocks = []
        file_notes = []
        if attachments:
            for att in attachments:
                if att.get("type") == "image_url" and att.get("image_url", {}).get("url"):
                    image_blocks.append({
                        "type": "image_url",
                        "image_url": {"url": att["image_url"]["url"]},
                    })
                    if att.get("filename"):
                        file_notes.append(f"[Image attached: {att['filename']} | path: {att.get('file_path', '')}]")
                elif att.get("file_path"):
                    file_notes.append(f"[File attached: {att.get('filename', '')} | path: {att['file_path']}]")

        db_text_content = "\n".join(file_notes + ([prompt] if prompt else [])).strip()

        if image_blocks:
            llm_user_content = [{"type": "text", "text": db_text_content or "Analyze this image."}] + image_blocks
        else:
            llm_user_content = db_text_content or prompt

        async with self.history_lock:
            self.history.append({"role": "user", "content": llm_user_content})
        await self.record_turn(
            role="user",
            content=db_text_content or prompt,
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
                    tools=mcp_manager.openai_tools,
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
                            
                        elif mcp_manager.is_known_tool(tc["name"]):
                            await self.emit("status_update", content=f"Running tool: {tc['name']}...")
                            try:
                                result = await mcp_manager.execute_tool(tc["name"], tc["arguments"])
                            except Exception as tool_err:
                                result = json.dumps({"error": f"Tool '{tc['name']}' failed: {tool_err}"})
                            await self.emit("tool_result", tool_call_id=tc["id"], name=tc["name"], result=result)
                            async with self.history_lock:
                                self.history.append({
                                    "role": "tool",
                                    "tool_call_id": tc["id"],
                                    "content": result,
                                })
                            self.schedule_metadata_emit(include_active_draft=False)
                            await self.record_turn(role="tool", content=result, tool_call_id=tc["id"])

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
            self.orchestrator.reset_context(token)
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
            msg_type = msg.get("type", "user")

            default_model = settings.instances[0].name if settings.instances else "default"
            model_name = msg.get("model_name") or default_model

            # 1. Spontaneous idle check-ins stay isolated and never pollute history if silent
            if msg_type == "system_impulse":
                prompt = (msg.get("prompt") or "").strip()
                if prompt:
                    await session.run_spontaneous_impulse(prompt, model_name)
                continue

            # 2. Sub-agent completion results trigger a real turn so ARIA synthesizes the output
            if msg_type == "background_result":
                bg_prompt = (msg.get("prompt") or "").strip()
                if not bg_prompt:
                    continue
                session.state = SessionState.STREAMING
                session.dialogue_task = asyncio.create_task(
                    session.run_turn(bg_prompt, model_name)
                )
                try:
                    await session.dialogue_task
                finally:
                    session.state = SessionState.IDLE
                    session.touch_activity()
                continue

            # 3. Normal user messages: coalesce rapid follow-ups arriving within 250ms
            await asyncio.sleep(0.25)
            merged_prompts = [msg.get("prompt", "")]
            collected_attachments = list(msg.get("attachments") or [])

            def _append_unity_attachment(frame: dict):
                img_url = (frame.get("image_url") or "").strip()
                f_path = (frame.get("file_path") or "").strip()
                f_name = (frame.get("file_name") or "").strip()
                if img_url:
                    collected_attachments.append({
                        "type": "image_url",
                        "image_url": {"url": img_url},
                        "filename": f_name,
                        "file_path": f_path,
                    })
                elif f_path:
                    collected_attachments.append({
                        "type": "file",
                        "filename": f_name,
                        "file_path": f_path,
                    })

            _append_unity_attachment(msg)

            while not session.inbox.empty():
                peek = session.inbox.get_nowait()
                if peek.get("type") in ("system_impulse", "background_result"):
                    # Re-queue non-user events so they run on the next loop pass cleanly
                    session.inbox.put_nowait(peek)
                    break
                if peek.get("prompt"):
                    merged_prompts.append(peek["prompt"])
                if peek.get("attachments"):
                    collected_attachments.extend(peek["attachments"])
                _append_unity_attachment(peek)

            combined_prompt = "\n".join(p for p in merged_prompts if p).strip()
            if not combined_prompt and not collected_attachments:
                continue

            session.state = SessionState.STREAMING
            session.dialogue_task = asyncio.create_task(
                session.run_turn(
                    combined_prompt,
                    model_name,
                    attachments=collected_attachments or None,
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
