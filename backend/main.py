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
from fastapi import FastAPI, File, HTTPException, Query, UploadFile, WebSocket, WebSocketDisconnect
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
from urllib.parse import quote

_TOOLS_DIR = Path("/ai-platform/tools")
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from tools.knowledge_memory import index_agent_turn
from trading.robinhood_sim import RobinhoodSimService
from tools.rh_data_gateway import RobinhoodDataGateway

from file_sync_router import (
    router as file_sync_router,
    start_file_watcher,
    stop_file_watcher,
    register_ws_session,
    unregister_ws_session,
    set_file_generating,
    to_rel_path,
    resolve_safe_path,
    ToolCallFileStreamer,
)

FILE_WRITE_TOOLS = {"write_file", "edit_file", "write_skill_file", "dump_to_tmp"}

# Caps concurrent bge-m3 embedding requests to avoid saturating CPU threads on port 8082
_QDRANT_INDEX_SEM = asyncio.Semaphore(2)

SYSTEM_PROMPT_PATH = Path("/ai-platform/prompts/SYSTEM_PROMPT.md")

TTS_BASE_URL = os.getenv("TTS_BASE_URL", "http://aria-tts-engine:8880")
TTS_VOICE = os.getenv("TTS_VOICE", "bf_isabella")
TTS_SPEED = float(os.getenv("TTS_SPEED", "1.12"))

# Split on sentence-ending punctuation (ignoring common abbreviations & decimals) or newlines
_SENTENCE_SPLIT_RE = re.compile(r"(?<!\bMr)(?<!\bMs)(?<!\bDr)(?<!\bProf)(?<!\bSt)(?<!\bvs)(?<!\be\.g)(?<!\bi\.e)(?<!\d)(?<=[.!?])\s+|\n+")
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[,;:\u2014])\s+")
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_URL_RE = re.compile(r"https?://\S+")
_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|/)[\w./\\-]+")
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_MARKDOWN_CLEAN_RE = re.compile(r"[*`#_~>|]+")

_TTS_HTTP_CLIENT: Optional[httpx.AsyncClient] = None

STT_BASE_URL = os.getenv("STT_BASE_URL", "http://aria-stt-engine:8000")
STT_MODEL = os.getenv("STT_MODEL", "Systran/faster-distil-whisper-small.en")

def _get_tts_client() -> httpx.AsyncClient:
    global _TTS_HTTP_CLIENT
    if _TTS_HTTP_CLIENT is None or _TTS_HTTP_CLIENT.is_closed:
        _TTS_HTTP_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0),
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=4, keepalive_expiry=30.0),
        )
    return _TTS_HTTP_CLIENT

compactor = ContextCompactor(default_max_ctx=131072)
mcp_manager = MCPToolManager()

async def lifespan(app: FastAPI):
    await db.connect()
    await SubAgentOrchestrator.ensure_schema()
    await RobinhoodSimService.ensure_schema()
    start_file_watcher(asyncio.get_running_loop())
    await RobinhoodDataGateway.cleanup_stale_data(db.pool)
    rh_cleanup_task = asyncio.create_task(RobinhoodDataGateway.run_periodic_cleanup(interval_seconds=21600))

    await mcp_manager.startup()
    SubAgentOrchestrator.register_with_mcp(mcp_manager)
    RobinhoodSimService.register_with_mcp(mcp_manager)
    #await RobinhoodSimService.sync_live_accounts_metadata()
    #asyncio.create_task(RobinhoodSimService.startup_historical_sync())

    try:
        yield
    finally:
        rh_cleanup_task.cancel()
        try:
            await rh_cleanup_task
        except asyncio.CancelledError:
            pass
        if _TTS_HTTP_CLIENT and not _TTS_HTTP_CLIENT.is_closed:
            await _TTS_HTTP_CLIENT.aclose()
        stop_file_watcher()
        await mcp_manager.shutdown()
        await db.disconnect()

app = FastAPI(lifespan=lifespan)

# Allow the frontend to connect
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"],)
app.include_router(metrics_router)
app.include_router(upload_router)
app.include_router(file_sync_router)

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

@app.get("/trading/account")
async def get_trading_account(account_id: str = "sim_mcp_default", symbols: Optional[str] = None):
    state = await RobinhoodSimService.get_account_state(
        account_id=account_id,
        include_watchlist_quotes=(symbols is None),
    )
    if symbols is not None and isinstance(state, dict):
        sym_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
        held_syms = [p["symbol"] for p in state.get("positions", [])]
        all_syms = list(dict.fromkeys(held_syms + sym_list))
        quotes = await RobinhoodSimService.fetch_batch_rh_quotes(all_syms) if all_syms else {}
        state["quotes"] = {
            s: {"symbol": s, "sub_account": quotes[s]["sub_account"], "price": quotes[s]["price"]}
            for s in sym_list
            if s in quotes
        }
    return state or {"error": "Account state unavailable"}

@app.post("/trading/order")
async def post_manual_trading_order(payload: Dict):
    return await RobinhoodSimService.place_order(
        symbol=payload.get("symbol", ""),
        side=payload.get("side", "BUY"),
        qty=float(payload.get("qty", 1)),
        order_type=payload.get("order_type", "MARKET"),
        limit_price=payload.get("limit_price"),
        rationale=payload.get("rationale", "Manual HUD order"),
        source="MANUAL-HUD",
        session_id=payload.get("session_id"),
    )
    
@app.get("/mcp/schema/{tool_name}")
async def get_mcp_tool_schema(tool_name: str):
    for t in mcp_manager.openai_tools:
        fn = t["function"]
        if fn["name"] == tool_name:
            return fn
    return {"error": f"Tool '{tool_name}' not found"}

@app.post("/mcp/test/{tool_name}")
async def test_mcp_tool(tool_name: str, payload: Dict = {}):
    raw = await mcp_manager.execute_tool(tool_name, json.dumps(payload))
    try:
        return json.loads(raw)
    except Exception:
        return {"raw": raw}
    
@app.get("/trading/watchlists")
async def get_trading_watchlists():
    return {"watchlists": await RobinhoodSimService.get_all_watchlists()}

@app.get("/trading/watchlists/{list_id}/items")
async def get_trading_watchlist_items(list_id: str):
    return {"list_id": list_id, "symbols": await RobinhoodSimService.get_watchlist_symbols(list_id)}

@app.post("/trading/watchlist")
async def post_trading_watchlist(payload: Dict):
    return await RobinhoodSimService.modify_watchlist_by_id(
        list_id=payload.get("list_id", "local_postgres"),
        action=payload.get("action", "add"),
        symbol=payload.get("symbol", ""),
    )

@app.get("/trading/historicals")
async def get_trading_historicals(symbol: str, range: str = "1D"):
    return await RobinhoodSimService.get_symbol_historicals(symbol=symbol, range_key=range)

@app.get("/trading/orders")
async def get_trading_orders(symbol: Optional[str] = None, executor_type: Optional[str] = None, limit: int = 50,):
    return {"orders": await RobinhoodSimService.get_order_history(symbol=symbol, executor_type=executor_type, limit=limit)}

@app.get("/trading/analytics")
async def get_trading_analytics(account_id: str = "sim_mcp_default"):
    return await RobinhoodSimService.get_analytics_summary(account_id=account_id)

@app.get("/trading/scanner")
async def get_trading_scanner():
    return await RobinhoodSimService.get_scanner_snapshot()

async def _transcribe_wav_bytes(audio_bytes: bytes, filename: str = "mic.wav") -> str:
    client = _get_tts_client()

    async def _post_transcription():
        return await client.post(
            f"{STT_BASE_URL}/v1/audio/transcriptions",
            files={"file": (filename, audio_bytes, "audio/wav")},
            data={
                "model": STT_MODEL,
                "language": "en",
                "response_format": "json",
            },
            timeout=60.0,
        )

    resp = await _post_transcription()
    if resp.status_code == 404:
        encoded_model = quote(STT_MODEL, safe="")
        dl = await client.post(f"{STT_BASE_URL}/v1/models/{encoded_model}", timeout=120.0)
        dl.raise_for_status()
        resp = await _post_transcription()

    resp.raise_for_status()
    payload = resp.json()
    return (payload.get("text") or "").strip()

@app.post("/stt/transcribe")
async def transcribe_audio(file: UploadFile = File(...)):
    audio_bytes = await file.read()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="Empty audio payload")
    try:
        text = await _transcribe_wav_bytes(audio_bytes, file.filename or "mic.wav")
        return {"text": text}
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"STT upstream error: {exc}")
    
class SessionState(str, Enum):
    IDLE = "idle"
    STREAMING = "streaming"
    INTERRUPTED = "interrupted"
    AWAITING_USER = "awaiting_user"
    
class SentenceTtsStreamer:
    """Buffers final assistant text into sentences and streams PCM16 audio over WebSocket."""

    def __init__(self, session: "AgentSession", voice: Optional[str] = None, speed: Optional[float] = None):
        self.session = session
        self.voice = voice or TTS_VOICE
        self.speed = speed or TTS_SPEED
        self._text_buf = ""
        self._sentence_queue: asyncio.Queue[Optional[str]] = asyncio.Queue()
        self._audio_queue: asyncio.Queue[Optional[bytes]] = asyncio.Queue(maxsize=12)
        self._synth_task: Optional[asyncio.Task] = None
        self._send_task: Optional[asyncio.Task] = None
        self._seq = 0
        self._cancelled = False

    def start(self):
        if self._synth_task is None or self._synth_task.done():
            self._cancelled = False
            self._synth_task = asyncio.create_task(self._synth_worker())
        if self._send_task is None or self._send_task.done():
            self._send_task = asyncio.create_task(self._send_worker())
            
    def _enqueue_clean_segments(self, raw_segment: str):
        cleaned = self._clean_for_speech(raw_segment)
        if not cleaned:
            return
        # Break long run-on sentences (>55 chars) at natural clause boundaries for lower first-byte latency
        if len(cleaned) > 55:
            clauses = _CLAUSE_SPLIT_RE.split(cleaned)
            buf = ""
            for clause in clauses:
                if len(buf) + len(clause) + 1 <= 160:
                    buf = f"{buf} {clause}".strip()
                else:
                    if buf:
                        self._sentence_queue.put_nowait(buf)
                    buf = clause
            if buf:
                self._sentence_queue.put_nowait(buf)
        else:
            self._sentence_queue.put_nowait(cleaned)

    def push_text(self, chunk: str):
        if self._cancelled or not chunk:
            return
        self._text_buf += chunk
        parts = _SENTENCE_SPLIT_RE.split(self._text_buf)
        self._text_buf = parts.pop()
        for sentence in parts:
            self._enqueue_clean_segments(sentence)

    async def finish(self):
        if self._cancelled:
            return
        if self._text_buf.strip():
            self._enqueue_clean_segments(self._text_buf)
        self._text_buf = ""
        self._sentence_queue.put_nowait(None)
        if self._synth_task:
            await self._synth_task
        if self._send_task:
            await self._send_task

    async def cancel(self):
        self._cancelled = True
        self._text_buf = ""
        for q in (self._sentence_queue, self._audio_queue):
            while not q.empty():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    break
        for task in (self._synth_task, self._send_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        await self.session.emit("audio_stop")

    @staticmethod
    def _clean_for_speech(text: str) -> str:
        text = re.sub(r"```[\s\(\S\)]*?```", " code block omitted. ", text)
        text = _MARKDOWN_LINK_RE.sub(r"\1", text)
        text = _URL_RE.sub(" link ", text)
        text = _UUID_RE.sub(" identifier ", text)
        text = _PATH_RE.sub(" file path ", text)
        text = re.sub(r"`([^`]+)`", r"\1", text)
        text = _MARKDOWN_CLEAN_RE.sub("", text)
        # Ensure spoken text has at least one alphanumeric character
        cleaned = " ".join(text.split()).strip()
        return cleaned if re.search(r"[A-Za-z0-9]", cleaned) else ""

    async def _synth_worker(self):
        client = _get_tts_client()
        try:
            while not self._cancelled:
                sentence = await self._sentence_queue.get()
                if sentence is None or self._cancelled:
                    break
                try:
                    async with client.stream(
                        "POST",
                        f"{TTS_BASE_URL}/v1/audio/speech",
                        json={
                            "model": "kokoro",
                            "input": sentence,
                            "voice": self.voice,
                            "response_format": "pcm",
                            "speed": self.speed,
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
                            if pcm_bytes:
                                await self._audio_queue.put(pcm_bytes)
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    print(f"[ARIA-TTS] Synthesis error: {exc}")
        finally:
            if not self._cancelled:
                await self._audio_queue.put(None)

    async def _send_worker(self):
        try:
            while not self._cancelled:
                pcm_bytes = await self._audio_queue.get()
                if pcm_bytes is None or self._cancelled:
                    break
                self._seq += 1
                if self._seq == 1:
                    # 40ms of 24kHz mono PCM16 silence (1920 bytes) prevents Unity AudioSource cold-start clipping
                    pcm_bytes = (b"\x00" * 1920) + pcm_bytes
                await self.session.emit(
                    "audio_chunk",
                    format="pcm_s16le",
                    sample_rate=24000,
                    seq=self._seq,
                    data=base64.b64encode(pcm_bytes).decode("ascii"),
                )
        except asyncio.CancelledError:
            pass
                    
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
        self.active_tools: List[Dict] = list(mcp_manager.openai_tools)

        self.orchestrator = SubAgentOrchestrator(self, mcp_manager)
    
    def schedule_metadata_emit(self, include_active_draft: bool = True):
        if getattr(self, "_meta_task", None) and not self._meta_task.done():
            return

        model_name = self.active_model_name or (settings.instances[0].name if settings.instances else "ARIA-27B-Multimodal")
        snapshot = self._get_processor_history()
        if include_active_draft:
            draft_text = self.active_draft.get("content", "")
            draft_reasoning = self.active_draft.get("reasoning", "")
            combined_draft = f"{draft_reasoning}\n{draft_text}".strip()
            if combined_draft:
                snapshot.append({"role": "assistant", "content": combined_draft})

        async def _compute_and_emit():
            try:
                segments, metrics = await asyncio.to_thread(processor.process_context, snapshot)

                # Calculate fixed overhead (system prompt + MCP tool JSON schemas)
                sys_prompt = load_aria_system_prompt()
                
                tools_blob = json.dumps(self.active_tools) if self.active_tools else ""
                overhead_tokens = await self._count_tokens_exact(f"{sys_prompt}\n{tools_blob}", model_name)

                # Exact tokenize segments concurrently
                counts = await asyncio.gather(*(self._count_tokens_exact(s.content, model_name) for s in segments))

                exact_raw_total = overhead_tokens
                formatted_segments = []
                for seg, exact_tok in zip(segments, counts):
                    exact_raw_total += exact_tok
                    # Preserve compression ratio if segment was summarized
                    ratio = (seg.compressed_count / seg.token_count) if seg.token_count > 0 else 1.0
                    exact_comp = int(round(exact_tok * ratio))
                    formatted_segments.append({
                        "id": seg.id,
                        "content": seg.content,
                        "level": seg.level.value,
                        "original_index": seg.original_index,
                        "token_count": exact_tok,
                        "compressed_count": exact_comp,
                    })

                slot_ctx = await Adapter.get_slot_ctx_size(model_name)
                usage_ratio = exact_raw_total / max(1, slot_ctx)
                warning_level = "high" if usage_ratio >= 0.80 else ("medium" if usage_ratio >= 0.60 else "low")

                await self.emit(
                    "metadata",
                    session_id=self.session_id,
                    context_segments=formatted_segments,
                    metrics={
                        "total_raw": exact_raw_total,
                        "total_compressed": sum(s["compressed_count"] for s in formatted_segments) + overhead_tokens,
                        "efficiency": metrics.efficiency_ratio,
                        "warning": warning_level,
                        "max_ctx": slot_ctx,
                    },
                )
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                print(f"[ARIA] Background metadata emit error: {exc}")

        self._meta_task = asyncio.create_task(_compute_and_emit())

    def touch_activity(self):
        self.last_activity_ts = time.monotonic()
        
    async def _count_tokens_exact(self, text: str, model_name: str) -> int:
        if not text:
            return 0
        llama_url = os.getenv("LLAMA_API_BASE_URL", "http://llama-cpp-server:8080")
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                resp = await client.post(
                    f"{llama_url}/tokenize",
                    json={
                        "model": model_name,
                        "content": text,
                        "add_special": False,
                    },
                )
                if resp.status_code == 200:
                    tokens = resp.json().get("tokens", [])
                    return len(tokens)
        except Exception:
            pass
        # Fallback heuristic if server is busy/reloading
        return max(1, len(text) // 4)

    async def sanitize_history_structure(self):
        async with self.history_lock:
            if not self.history:
                return

            repaired: List[Dict] = []
            i = 0
            while i < len(self.history):
                msg = self.history[i]

                if (msg["role"] == "user" and repaired and repaired[-1]["role"] == "user" and isinstance(msg.get("content"), str) and isinstance(repaired[-1].get("content"), str)):
                    repaired[-1]["content"] = (f"{repaired[-1]['content']}\n{msg['content']}".strip())
                    i += 1
                    continue

                repaired.append(msg)

                if msg["role"] == "assistant" and msg.get("tool_calls"):
                    expected_ids = {tc["id"] for tc in msg["tool_calls"]}
                    seen_ids = set()
                    j = i + 1
                    while (j < len(self.history) and self.history[j]["role"] == "tool"):
                        seen_ids.add(self.history[j].get("tool_call_id"))
                        j += 1

                    missing_ids = expected_ids - seen_ids
                    for mid in missing_ids:
                        repaired.append(
                            {
                                "role": "tool",
                                "tool_call_id": mid,
                                "content": json.dumps({"status": "interrupted_by_user"}),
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
        has_useful_reasoning = (raw_reasoning is not None and len(raw_reasoning) >= 80)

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
        ok = await Adapter.stop_reasoning(self.active_model_name, self.active_completion_id)
        if ok:
            await self.emit("status_update", content="Reasoning ended early — transitioning to response...",)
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
                
    async def detach_foreground_turn(self):
        """Silences TTS immediately and promotes the active turn to a detached background task."""
        if self.active_tts is not None:
            self.active_tts._cancelled = True
            try:
                await self.active_tts.cancel()
            except Exception:
                pass
            self.active_tts = None

        task = self.dialogue_task
        if task and not task.done():
            self.bg_tasks.add(task)
            task.add_done_callback(self.bg_tasks.discard)
            self.dialogue_task = None
            self.active_draft = {"reasoning": "", "content": "", "tool_calls": []}
            self.state = SessionState.IDLE
            await self.emit("status_update", content="Previous task moved to background — listening...",)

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
                await self.ws.send_text(json.dumps({"type": msg_type, **payload}))
            except Exception:
                pass

    def _get_processor_history(self) -> List[Dict]:
        clean = []
        for m in self.history:
            role = m.get("role", "user")
            content = m.get("content")
            if isinstance(content, list):
                text_parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"]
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

    async def event_loop(self):
        """Main non-blocking session loop; spawns dialogue tasks without blocking WebSocket reads."""
        try:
            while self.running:
                event = await self.inbox.get()
                if not self.running:
                    break

                # Wait only if a foreground task is still attached (detached tasks run in bg_tasks)
                if self.dialogue_task and not self.dialogue_task.done():
                    try:
                        await self.dialogue_task
                    except asyncio.CancelledError:
                        pass

                task = asyncio.create_task(self.run_turn(event))
                self.dialogue_task = task

                def _clear_fg_task(t: asyncio.Task):
                    if self.dialogue_task is t:
                        self.dialogue_task = None

                task.add_done_callback(_clear_fg_task)
        except asyncio.CancelledError:
            pass
        
    async def run_turn(self, model_name: str, reasoning_effort: str = "medium"):
        def is_detached() -> bool:
            return asyncio.current_task() is not self.dialogue_task
        
        effort_rank = {"none": 0, "low": 1, "medium": 2, "high": 3, "xhigh": 4}
        current_effort = (reasoning_effort or "medium").strip().lower()

        self.state = SessionState.STREAMING
        self.active_model_name = model_name
        self.active_completion_id = None
        orch_token = self.orchestrator.bind_context()
        trade_token = RobinhoodSimService.bind_session(self)
        tool_token = MCPToolManager.bind_session(self)
        max_passes = 25

        try:
            for pass_idx in range(max_passes):
                slot_ctx_limit = await Adapter.get_slot_ctx_size(model_name)
                
                # Escalate voice/low turn to at least 'medium' once tools kick off or turn moves to background
                if (pass_idx > 0 or is_detached()) and effort_rank.get(current_effort, 2) < effort_rank["medium"]:
                    current_effort = "medium"

                async with self.history_lock:
                    sys_prompt = load_aria_system_prompt()
                    if not is_detached():
                        self.history, compact_stats = await compactor.compact_if_needed(
                            session_id=self.session_id,
                            history=self.history,
                            model_name=model_name,
                            max_ctx=slot_ctx_limit,
                            user_id=self.user_id,
                        )
                    else:
                        compact_stats = None

                    non_sys = [m for m in self.history if m.get("role") != "system"]
                    self.history = [{"role": "system", "content": sys_prompt}] + non_sys
                    messages_snapshot = list(self.history)

                if compact_stats and not is_detached():
                    await self.emit(
                        "status_update",
                        content=(
                            f"Context compacted ({compact_stats['strategy']}): "
                            f"{compact_stats['before_tokens']} -> {compact_stats['after_tokens']} tokens"
                        ),
                    )
                    await self.emit("context_compacted", **compact_stats)

                if not is_detached():
                    self.schedule_metadata_emit(include_active_draft=False)
                    self.active_draft = {
                        "content": "",
                        "reasoning": "",
                        "tool_calls": [],
                        "model": model_name,
                    }

                tts: Optional[SentenceTtsStreamer] = None
                if self.tts_enabled and not is_detached():
                    tts = SentenceTtsStreamer(self)
                    self.active_tts = tts
                    tts.start()

                assistant_chunks: List[str] = []
                reasoning_chunks: List[str] = []
                tool_calls: List[Dict] = []
                token_tick = 0
                file_streamer = ToolCallFileStreamer()

                async for event in Adapter.call_llm_events(
                    model_name=model_name,
                    messages=messages_snapshot,
                    tools=self.active_tools,
                    reasoning_control=True,
                    reasoning_effort=current_effort,
                ):
                    self.touch_activity()
                    ev_type = event.get("type")

                    # If detached mid-stream, immediately kill this turn's TTS without touching foreground active_tts
                    if is_detached() and tts is not None and not tts._cancelled:
                        await tts.cancel()
                        tts = None

                    if ev_type == "stream_started":
                        if not is_detached():
                            self.active_completion_id = event.get("completion_id")

                    elif ev_type == "reasoning":
                        chunk = event.get("chunk", "")
                        reasoning_chunks.append(chunk)
                        if not is_detached():
                            self.active_draft["reasoning"] += chunk
                            await self.emit("reasoning_chunk", chunk=chunk)
                            token_tick += 1
                            if token_tick % 25 == 0:
                                self.schedule_metadata_emit(include_active_draft=True)

                    elif ev_type == "content":
                        chunk = event.get("chunk", "")
                        assistant_chunks.append(chunk)
                        if not is_detached():
                            self.active_draft["content"] += chunk
                            await self.emit("content_chunk", chunk=chunk)
                            token_tick += 1
                            if token_tick % 25 == 0:
                                self.schedule_metadata_emit(include_active_draft=True)

                            if tts is not None and not tool_calls:
                                tts.push_text(chunk)

                    elif ev_type == "tool_call":
                        tc = event["tool_call"]
                        tool_calls.append(tc)
                        if tts is not None:
                            await tts.cancel()
                            if self.active_tts is tts:
                                self.active_tts = None
                            tts = None
                        if not is_detached():
                            self.active_draft["tool_calls"].append(tc)
                            await self.emit("tool_call", tool=tc)

                    elif ev_type == "timings":
                        if not is_detached():
                            await self.emit(
                                "timings",
                                timings=event.get("timings", {}),
                                total_context_tokens=event.get("total_context_tokens", 0),
                                max_slot_tokens=slot_ctx_limit,
                            )
                            
                    elif ev_type == "tool_call_delta":
                        if not is_detached():
                            await file_streamer.feed_delta(
                                self,
                                event.get("index", 0),
                                event.get("name"),
                                event.get("arguments_delta"),
                            )

                if not is_detached():
                    self.active_completion_id = None

                raw_reply = "".join(assistant_chunks)
                full_reply, _ = compactor.sanitize_unfinished_output(raw_reply)
                full_reasoning = "".join(reasoning_chunks) or None

                if tts is not None:
                    if self.tts_enabled and not tool_calls and not is_detached():
                        await tts.finish()
                    else:
                        await tts.cancel()
                    if self.active_tts is tts:
                        self.active_tts = None
                    tts = None

                if not is_detached():
                    self.active_draft = {
                        "content": "",
                        "reasoning": "",
                        "tool_calls": [],
                        "model": None,
                    }

                # Final response pass (no tool calls)
                if not tool_calls:
                    if full_reply or full_reasoning:
                        async with self.history_lock:
                            self.history.append({"role": "assistant", "content": full_reply})
                        await self.record_turn(
                            role="assistant",
                            content=full_reply,
                            reasoning=full_reasoning,
                            model=model_name,
                        )
                    if is_detached():
                        # Notify HUD cleanly without injecting a fake user message loop
                        if full_reply:
                            await self.emit("status_update", content=f"[BG COMPLETE] {full_reply[:140]}",)
                    else:
                        self.schedule_metadata_emit(include_active_draft=False)
                    break

                # Tool execution pass (continues silently even if detached!)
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
                        if is_detached():
                            tool_result_str = json.dumps({"note": "Turn moved to background; proceed autonomously or defer clarification."})
                        else:
                            parsed_args = json.loads(t_args or "{}")
                            question = parsed_args.get("question", "Could you clarify what you need?")
                            self.state = SessionState.AWAITING_USER

                            if self.tts_enabled:
                                clarify_tts = SentenceTtsStreamer(self)
                                self.active_tts = clarify_tts
                                clarify_tts.start()
                                clarify_tts.push_text(question)
                                await clarify_tts.finish()
                                if self.active_tts is clarify_tts:
                                    self.active_tts = None

                            user_reply = await self.ask_user(question, model_name)
                            self.state = SessionState.STREAMING
                            tool_result_str = json.dumps({"user_answer": user_reply})
                    else:
                        if not is_detached():
                            await self.emit("status_update", content=f"Running tool: {t_name}...")
                        try:
                            if t_name in FILE_WRITE_TOOLS:
                                try:
                                    parsed = json.loads(t_args or "{}")
                                    raw_p = parsed.get("file_path") or (
                                        f"skills/{parsed.get('skill_name')}/{parsed.get('subpath', 'SKILL.md')}"
                                        if t_name == "write_skill_file"
                                        else f"workspace/tmp/{parsed.get('name', 'dump')}.md"
                                    )
                                    rel_p = to_rel_path(resolve_safe_path(raw_p))
                                    set_file_generating(rel_p, True)
                                    await self.emit(
                                        "file_stream_start",
                                        path=rel_p,
                                        mode="diff" if t_name == "edit_file" else "write",
                                        content=parsed.get("content", "") if t_name != "edit_file" else "",
                                        old_string=parsed.get("old_string", ""),
                                        new_string=parsed.get("new_string", ""),
                                    )
                                except Exception:
                                    rel_p = None
                            tool_result = await mcp_manager.execute_tool(t_name, t_args)
                            
                            # Immediately after mcp_manager.execute_tool(...) finishes:
                            if t_name in FILE_WRITE_TOOLS and rel_p:
                                set_file_generating(rel_p, False)
                                await self.emit("file_stream_end", path=rel_p)
                        except Exception as tool_err:
                            tool_result = json.dumps({"error": f"Tool '{t_name}' failed: {tool_err}"})
                        tool_result_str = str(tool_result)

                    if not is_detached():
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

                if not is_detached():
                    self.schedule_metadata_emit(include_active_draft=False)
                    
                for rel_p in file_streamer.get_tracked_paths():
                    set_file_generating(rel_p, False)
                    await self.emit("file_stream_end", path=rel_p)

        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[ARIA] run_turn error: {exc}")
            if not is_detached():
                await self.emit("error", message=str(exc))
        finally:
            RobinhoodSimService.reset_session(trade_token)
            MCPToolManager.reset_session(tool_token)
            self.orchestrator.reset_context(orch_token)
            if not is_detached():
                self.active_completion_id = None
                if self.active_tts is not None:
                    if not self.active_tts._cancelled:
                        try:
                            await self.active_tts.cancel()
                        except Exception:
                            pass
                    self.active_tts = None

                if self.state != SessionState.INTERRUPTED:
                    self.state = SessionState.IDLE
                await self.emit("done", session_id=self.session_id)

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket, session_id: Optional[str] = Query(default=None), user_id: str = Query(default="zakk"),):
    await websocket.accept()
    default_model = (settings.instances[0].name if settings.instances else "ARIA-27B-Multimodal")
    session = AgentSession(websocket, session_id=session_id, user_id=user_id)
    register_ws_session(session)
    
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
                #print(f"[ARIA WS RECV] {raw[:300]}")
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
                    model_name = (data.get("model_name") or data.get("model") or default_model)
                    slot_ctx = await Adapter.get_slot_ctx_size(model_name)
                    await session.emit("status_update", content="Compacting conversation context...")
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
                    workers = await SubAgentOrchestrator.get_session_workers(session.session_id)
                    await session.emit("subagent_sync", session_id=session.session_id, workers=workers,)

                elif msg_type == "cancel_subagent":
                    task_id = data.get("task_id", "")
                    if task_id:
                        await session.orchestrator.cancel_worker(task_id)
                        
                elif msg_type == "voice_interrupt":
                    asyncio.create_task(session.detach_foreground_turn())
                    
                elif msg_type == "voice_audio":
                    b64_wav = data.get("data") or ""
                    if not b64_wav:
                        continue

                    req_sid = data.get("session_id")
                    if req_sid and req_sid != session.session_id:
                        await _switch_session(req_sid)

                    try:
                        wav_bytes = base64.b64decode(b64_wav)
                        prompt_text = await _transcribe_wav_bytes(wav_bytes)
                    except Exception as stt_err:
                        print(f"[ARIA-STT] WS transcription failed: {stt_err}")
                        continue

                    if not prompt_text:
                        continue

                    if session.pending_question is not None and not session.pending_question.done():
                        await session.emit("voice_transcribed", text=prompt_text)
                        session.pending_question.set_result(prompt_text)
                        continue

                    await session.emit("voice_transcribed", text=prompt_text)
                    model_name = (data.get("model_name") or data.get("model") or default_model)
                    event = {
                        "type": "user_message",
                        "prompt": prompt_text,
                        "model": model_name,
                        "is_voice": True,
                    }
                    is_busy = (
                        session.dialogue_task is not None
                        and not session.dialogue_task.done()
                    ) or session.active_tts is not None

                    if is_busy:
                        await session.detach_foreground_turn()
                    await session.enqueue_event(event)

                elif msg_type in ("message", "chat", "user_message", "voice_message"):
                    req_sid = data.get("session_id")
                    if req_sid and req_sid != session.session_id:
                        await _switch_session(req_sid)

                    prompt_text = (data.get("prompt") or data.get("content") or data.get("text") or "")
                    image_url = (data.get("image_url") or "").strip()
                    file_path = (data.get("file_path") or "").strip()
                    file_name = (data.get("file_name") or "").strip()

                    if not prompt_text and not image_url and not file_path:
                        continue

                    model_name = (data.get("model_name") or data.get("model") or default_model)

                    if (session.pending_question is not None and not session.pending_question.done()):
                        session.pending_question.set_result(str(prompt_text))
                        continue
                    is_voice = (msg_type == "voice_message") or bool(data.get("is_voice", False))
                    event = {
                        "type": "user_message",
                        "prompt": prompt_text,
                        "image_url": image_url,
                        "file_path": file_path,
                        "file_name": file_name,
                        "attachments": list(data.get("attachments") or []),
                        "model": model_name,
                        "is_voice": is_voice,
                    }
                    is_busy = (session.dialogue_task is not None and not session.dialogue_task.done()) or session.active_tts is not None

                    if is_busy:
                        if is_voice:
                            await session.detach_foreground_turn()
                            await session.enqueue_event(event)
                        else:
                            asyncio.create_task(_interrupt_and_enqueue(event))
                    else:
                        await session.enqueue_event(event)
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            print(f"[ARIA] WebSocket receiver error: {exc}")

    async def worker():
        def _spawn_foreground_turn(target_model: str, target_effort: str = "medium"):
            task = asyncio.create_task(session.run_turn(model_name=target_model, reasoning_effort=target_effort))
            session.dialogue_task = task

            def _on_done(t: asyncio.Task):
                if session.dialogue_task is t:
                    session.dialogue_task = None

            task.add_done_callback(_on_done)

        try:
            while True:
                event = await session.inbox.get()
                #print(f"[ARIA WORKER] dequeued event: {event.get('type')}")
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
                    bg_text = (event.get("prompt") or event.get("content") or "").strip()
                    if not bg_text:
                        continue
                    async with session.history_lock:
                        session.history.append({"role": "user", "content": bg_text})
                    await session.record_turn(role="user", content=bg_text)
                    session.schedule_metadata_emit(include_active_draft=False)

                    if session.dialogue_task and not session.dialogue_task.done():
                        await session.detach_foreground_turn()
                    _spawn_foreground_turn(model_name)
                    continue

                if ev_type == "user_message":
                    # Coalesce rapid consecutive messages within 150ms
                    if not event.get("is_voice"):
                        await asyncio.sleep(0.15)
                    batch = [event]
                    while not session.inbox.empty():
                        peek = session.inbox.get_nowait()
                        if peek.get("type") != "user_message":
                            session.inbox.put_nowait(peek)
                            break
                        batch.append(peek)

                    is_voice_batch = any(bool(item.get("is_voice", False)) for item in batch)
                    default_effort = "low" if is_voice_batch else "medium"
                    active_effort = next((item.get("reasoning_effort") for item in batch if item.get("reasoning_effort")), default_effort,)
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
                            image_blocks.append({"type": "image_url", "image_url": {"url": img_url}})
                            if f_name or f_path:
                                file_notes.append(f"[Image attached: {f_name} | path: {f_path}]")
                            db_attachments.append(
                                {
                                    "type": "image_url",
                                    "image_url": {"url": img_url},
                                    "filename": f_name,
                                    "file_path": f_path,
                                }
                            )
                        elif f_path:
                            file_notes.append(f"[File attached: {f_name} | path: {f_path}]")
                            db_attachments.append(
                                {
                                    "type": "file",
                                    "filename": f_name,
                                    "file_path": f_path,
                                }
                            )

                        for att in item.get("attachments") or []:
                            db_attachments.append(att)
                            if (att.get("type") == "image_url" and att.get("image_url", {}).get("url")):
                                image_blocks.append({"type": "image_url", "image_url": {"url": att["image_url"]["url"]},})
                            elif att.get("file_path"):
                                file_notes.append(f"[File attached: {att.get('filename', '')} | path: {att['file_path']}]")

                    combined_prompt = "\n".join(merged_prompts).strip()
                    db_text = "\n".join(file_notes + ([combined_prompt] if combined_prompt else [])).strip()

                    if not db_text and not image_blocks:
                        print("[ARIA WORKER] Empty user_message dropped")
                        continue

                    voice_prefix = (
                        "[VOICE TURN: Respond directly in concise, natural spoken prose. "
                        "Keep internal reasoning minimal unless executing tools.]\n"
                        if is_voice_batch
                        else ""
                    )
                    if image_blocks:
                        llm_content = [{"type": "text", "text": voice_prefix + (db_text or "Analyze this image.")}] + image_blocks
                    else:
                        llm_content = voice_prefix + db_text

                    async with session.history_lock:
                        is_new_conv = len(session.history) <= 1
                        session.history.append({"role": "user", "content": llm_content})

                    auto_title = ((combined_prompt or db_text)[:60] if is_new_conv else None)
                    await session.record_turn(role="user", content=db_text or "", attachments=db_attachments or None, conversation_name=auto_title,)
                    session.schedule_metadata_emit(include_active_draft=False)

                    if session.dialogue_task and not session.dialogue_task.done():
                        if is_voice_batch:
                            await session.detach_foreground_turn()
                        else:
                            await session.barge_in()

                    print(f"[ARIA WORKER] Starting run_turn for model={model_name}, effort={active_effort}")
                    _spawn_foreground_turn(model_name, active_effort)
        except asyncio.CancelledError:
            raise
        except Exception as loop_exc:
            import traceback
            print(f"[ARIA WORKER ERROR] {loop_exc}")
            traceback.print_exc()
            await session.emit("error", message=str(loop_exc))

    async def impulse_scheduler():
        """Periodically checks if ARIA should chime in naturally during idle pauses."""
        try:
            while True:
                await asyncio.sleep(1800)
                idle_seconds = time.monotonic() - session.last_activity_ts
                if (session.state == SessionState.IDLE and 25 <= idle_seconds <= 180 and session.history):
                    await session.run_spontaneous_impulse(f"User has been quiet for {int(idle_seconds)}s.", default_model,)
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
        unregister_ws_session(session)
        await session.barge_in()
        await session.orchestrator.cancel_all()
        await session.orchestrator.stop_bus_listener()
        for bg in list(session.bg_tasks):
            bg.cancel()

@app.websocket("/ws/realtime")
async def realtime_audio_proxy(ws: WebSocket, model: str = Query(default="ARIA-27B-Multimodal"), transcription: bool = Query(default=False),):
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
                        text_frame = (raw if isinstance(raw, str) else raw.decode("utf-8"))
                        await ws.send_text(text_frame)
                except Exception:
                    pass

            await asyncio.gather(client_to_llama(), llama_to_client())
    except Exception as exc:
        if ws.client_state == WebSocketState.CONNECTED:
            await ws.send_text(json.dumps({"type": "error", "error": {"message": str(exc)}}))
        await ws.close()
