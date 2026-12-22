import asyncio
import hashlib
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer

SANDBOX_ROOT = Path("/ai-platform").resolve()
IGNORED_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", ".mcp-auth", "Library", "Temp", "Logs"}

router = APIRouter(prefix="/files", tags=["files"])

# Active WebSocket broadcast callbacks registered by AgentSession
_WS_LISTENERS: Set[Any] = set()
# Paths currently being written/streamed by an LLM tool call (locked from Unity edits)
_GENERATING_PATHS: Dict[str, float] = {}
# Short-lived (path, sha256) tuples written by Unity so watchdog ignores its own saves
_ECHO_IGNORE: Dict[str, tuple[str, float]] = {}


def register_ws_session(session: Any):
    _WS_LISTENERS.add(session)

def unregister_ws_session(session: Any):
    _WS_LISTENERS.discard(session)

def set_file_generating(rel_or_abs_path: str, is_generating: bool):
    try:
        rel = to_rel_path(resolve_safe_path(rel_or_abs_path))
    except Exception:
        rel = rel_or_abs_path.lstrip("/")
    if is_generating:
        _GENERATING_PATHS[rel] = time.monotonic()
    else:
        _GENERATING_PATHS.pop(rel, None)

def is_file_generating(rel_path: str) -> bool:
    ts = _GENERATING_PATHS.get(rel_path)
    if ts is None:
        return False
    # Auto-expire stale locks after 120s as a safety net
    if time.monotonic() - ts > 120.0:
        _GENERATING_PATHS.pop(rel_path, None)
        return False
    return True

def resolve_safe_path(path_str: str) -> Path:
    clean = (path_str or "").strip()
    if not clean or clean in (".", "/"):
        return SANDBOX_ROOT
    candidate = Path(clean)
    if not candidate.is_absolute():
        candidate = SANDBOX_ROOT / candidate
    resolved = candidate.resolve()
    if resolved != SANDBOX_ROOT and SANDBOX_ROOT not in resolved.parents:
        raise HTTPException(status_code=403, detail=f"Path outside sandbox: {path_str}")
    return resolved

def to_rel_path(resolved: Path) -> str:
    if resolved == SANDBOX_ROOT:
        return ""
    return resolved.relative_to(SANDBOX_ROOT).as_posix()

def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()

async def broadcast_file_event(msg_type: str, **payload):
    if not _WS_LISTENERS:
        return
    dead = []
    for sess in list(_WS_LISTENERS):
        try:
            await sess.emit(msg_type, **payload)
        except Exception:
            dead.append(sess)
    for d in dead:
        _WS_LISTENERS.discard(d)

# --- Watchdog Two-Way Disk Watcher ---

class _WorkspaceEventHandler(FileSystemEventHandler):
    def __init__(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop
        self._pending: Dict[str, tuple[str, bool, float]] = {}
        self._flush_scheduled = False

    def _should_ignore(self, path_str: str) -> bool:
        parts = Path(path_str).parts
        return any(p in IGNORED_DIRS or p.startswith(".") for p in parts)

    def on_any_event(self, event: FileSystemEvent):
        if event.event_type not in ("created", "modified", "deleted", "moved"):
            return
        target_str = getattr(event, "dest_path", None) or event.src_path
        if self._should_ignore(target_str):
            return
        try:
            rel = to_rel_path(Path(target_str).resolve())
        except Exception:
            return
        if not rel:
            return

        ev_kind = "created" if event.event_type == "moved" else event.event_type
        self._pending[rel] = (ev_kind, event.is_directory, time.monotonic())
        if not self._flush_scheduled:
            self._flush_scheduled = True
            self.loop.call_soon_threadsafe(self._schedule_flush)

    def _schedule_flush(self):
        asyncio.create_task(self._debounced_flush())

    async def _debounced_flush(self):
        await asyncio.sleep(0.15)
        items = list(self._pending.items())
        self._pending.clear()
        self._flush_scheduled = False

        now = time.monotonic()
        for rel, (ev_kind, is_dir, _) in items:
            # Skip disk echoes while the LLM is actively streaming into this file
            if is_file_generating(rel):
                continue

            full = SANDBOX_ROOT / rel
            sha = ""
            if not is_dir and full.is_file() and ev_kind != "deleted":
                try:
                    content = full.read_text(encoding="utf-8", errors="replace")
                    sha = _sha256_text(content)
                    ignored = _ECHO_IGNORE.get(rel)
                    if ignored and ignored[0] == sha and (now - ignored[1]) < 3.0:
                        continue
                except Exception:
                    pass

            await broadcast_file_event(
                "fs_disk_event",
                event=ev_kind,
                path=rel,
                is_dir=is_dir,
                sha256=sha,
            )

_OBSERVER: Optional[Observer] = None

def start_file_watcher(loop: asyncio.AbstractEventLoop):
    global _OBSERVER
    if _OBSERVER is not None:
        return
    handler = _WorkspaceEventHandler(loop)
    obs = Observer()
    obs.schedule(handler, str(SANDBOX_ROOT), recursive=True)
    obs.start()
    _OBSERVER = obs

def stop_file_watcher():
    global _OBSERVER
    if _OBSERVER is not None:
        _OBSERVER.stop()
        _OBSERVER.join(timeout=2.0)
        _OBSERVER = None

# --- REST Endpoints ---

def _build_tree(base: Path, max_depth: int = 5, depth: int = 0) -> List[Dict[str, Any]]:
    if depth > max_depth or not base.is_dir():
        return []
    entries: List[Dict[str, Any]] = []
    try:
        children = sorted(base.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except PermissionError:
        return []

    for child in children:
        if child.name in IGNORED_DIRS or child.name.startswith("."):
            continue
        rel = to_rel_path(child)
        if child.is_dir():
            entries.append({
                "name": child.name,
                "path": rel,
                "is_dir": True,
                "children": _build_tree(child, max_depth=max_depth, depth=depth + 1),
            })
        else:
            try:
                size = child.stat().st_size
            except OSError:
                size = 0
            entries.append({
                "name": child.name,
                "path": rel,
                "is_dir": False,
                "size": size,
            })
    return entries

@router.get("/tree")
async def get_file_tree(root: str = Query(default="workspace"), max_depth: int = Query(default=5)):
    target = resolve_safe_path(root)
    if not target.exists():
        target.mkdir(parents=True, exist_ok=True)
    return {
        "root": to_rel_path(target),
        "nodes": _build_tree(target, max_depth=max_depth),
    }

@router.get("/content")
async def get_file_content(path: str):
    target = resolve_safe_path(path)
    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"File not found: {path}")
    rel = to_rel_path(target)
    text = target.read_text(encoding="utf-8", errors="replace")
    return {
        "path": rel,
        "content": text,
        "sha256": _sha256_text(text),
        "is_generating": is_file_generating(rel),
        "size": len(text),
    }

class SaveFilePayload(BaseModel):
    path: str
    content: str

@router.post("/save")
async def save_file_content(payload: SaveFilePayload):
    target = resolve_safe_path(payload.path)
    rel = to_rel_path(target)
    if is_file_generating(rel):
        raise HTTPException(status_code=409, detail="File is currently being generated by ARIA.")

    target.parent.mkdir(parents=True, exist_ok=True)
    sha = _sha256_text(payload.content)
    _ECHO_IGNORE[rel] = (sha, time.monotonic())
    target.write_text(payload.content, encoding="utf-8")
    return {"status": "saved", "path": rel, "sha256": sha}

class CreateNodePayload(BaseModel):
    path: str
    is_dir: bool = False
    content: str = ""

@router.post("/create")
async def create_fs_node(payload: CreateNodePayload):
    target = resolve_safe_path(payload.path)
    rel = to_rel_path(target)
    if target.exists():
        raise HTTPException(status_code=409, detail=f"Already exists: {rel}")
    if payload.is_dir:
        target.mkdir(parents=True, exist_ok=True)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        sha = _sha256_text(payload.content)
        _ECHO_IGNORE[rel] = (sha, time.monotonic())
        target.write_text(payload.content, encoding="utf-8")
    return {"status": "created", "path": rel, "is_dir": payload.is_dir}

@router.delete("/node")
async def delete_fs_node(path: str):
    target = resolve_safe_path(path)
    rel = to_rel_path(target)
    if not rel or target == SANDBOX_ROOT:
        raise HTTPException(status_code=403, detail="Cannot delete sandbox root.")
    if is_file_generating(rel):
        raise HTTPException(status_code=409, detail="Cannot delete file while ARIA is writing to it.")
    if not target.exists():
        raise HTTPException(status_code=404, detail="Path not found.")
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()
    return {"status": "deleted", "path": rel}

class ToolCallFileStreamer:
    """
    Incrementally parses streaming OpenAI-format tool_call JSON arguments
    for file-writing tools and emits live file_stream_start / file_stream_chunk events.
    """
    FILE_TOOLS = {"write_file", "edit_file", "write_skill_file", "dump_to_tmp"}

    def __init__(self):
        # tool_call index -> state dict
        self._calls: Dict[int, Dict[str, Any]] = {}

    def register_tool_name(self, idx: int, name: str):
        if name not in self.FILE_TOOLS:
            return
        self._calls.setdefault(idx, {
            "name": name,
            "buf": "",
            "started": False,
            "rel_path": None,
            "emitted_len": 0,
            "old_emitted": False,
        })

    @staticmethod
    def _extract_partial_json_string(raw_buf: str, key: str) -> tuple[Optional[str], bool]:
        """
        Finds `"key": "..."` in an incomplete JSON object buffer.
        Returns (unescaped_value_so_far, is_complete).
        """
        m = re.search(rf'"{re.escape(key)}"\s*:\s*"', raw_buf)
        if not m:
            return None, False

        i = m.end()
        out: List[str] = []
        n = len(raw_buf)
        while i < n:
            ch = raw_buf[i]
            if ch == "\\":
                if i + 1 >= n:
                    # Incomplete escape sequence at tail of chunk; wait for next delta
                    break
                nxt = raw_buf[i + 1]
                if nxt == "n":
                    out.append("\n")
                elif nxt == "r":
                    out.append("\r")
                elif nxt == "t":
                    out.append("\t")
                elif nxt == "u":
                    if i + 6 <= n:
                        try:
                            out.append(chr(int(raw_buf[i + 2 : i + 6], 16)))
                            i += 6
                            continue
                        except ValueError:
                            out.append(nxt)
                    else:
                        break
                else:
                    out.append(nxt)
                i += 2
            elif ch == '"':
                return "".join(out), True
            else:
                out.append(ch)
                i += 1

        return "".join(out), False

    def _resolve_target_path(self, state: Dict[str, Any]) -> Optional[str]:
        t_name = state["name"]
        buf = state["buf"]

        if t_name in ("write_file", "edit_file"):
            fp, done = self._extract_partial_json_string(buf, "file_path")
            if done and fp:
                return to_rel_path(resolve_safe_path(fp))
        elif t_name == "write_skill_file":
            sk, sk_done = self._extract_partial_json_string(buf, "skill_name")
            sub, sub_done = self._extract_partial_json_string(buf, "subpath")
            if sk_done and sk:
                subpath = sub if (sub_done and sub) else "SKILL.md"
                return to_rel_path(resolve_safe_path(f"skills/{sk}/{subpath}"))
        elif t_name == "dump_to_tmp":
            nm, nm_done = self._extract_partial_json_string(buf, "name")
            if nm_done and nm:
                return to_rel_path(resolve_safe_path(f"workspace/tmp/{nm}.md"))
        return None

    async def feed_delta(self, session: Any, idx: int, name_delta: Optional[str], arg_delta: Optional[str]):
        if name_delta:
            self.register_tool_name(idx, name_delta)

        state = self._calls.get(idx)
        if not state:
            return

        if arg_delta:
            state["buf"] += arg_delta

        # 1. Wait until the target file path has finished streaming before opening/locking in Unity
        if not state["started"]:
            rel_p = self._resolve_target_path(state)
            if not rel_p:
                return
            state["rel_path"] = rel_p
            state["started"] = True
            set_file_generating(rel_p, True)
            await session.emit(
                "file_stream_start",
                path=rel_p,
                mode="diff" if state["name"] == "edit_file" else "write",
                content="",
                old_string="",
                new_string="",
            )

        rel_p = state["rel_path"]
        t_name = state["name"]
        buf = state["buf"]

        # 2. For edit_file, emit old_string lines once complete before streaming new_string
        if t_name == "edit_file" and not state["old_emitted"]:
            old_val, old_done = self._extract_partial_json_string(buf, "old_string")
            if old_done and old_val is not None:
                state["old_emitted"] = True
                old_diff = "\n".join(f"- {line}" for line in old_val.split("\n")) + "\n"
                await session.emit("file_stream_chunk", path=rel_p, chunk=old_diff)

        # 3. Stream incremental content / new_string delta characters
        target_key = "new_string" if t_name == "edit_file" else "content"
        val, _ = self._extract_partial_json_string(buf, target_key)
        if val is not None and len(val) > state["emitted_len"]:
            new_slice = val[state["emitted_len"] :]
            state["emitted_len"] = len(val)
            if t_name == "edit_file":
                # Prefix streamed replacement lines with '+' for live diff highlighting
                new_slice = new_slice.replace("\n", "\n+ ")
                if state["emitted_len"] == len(new_slice):
                    new_slice = "+ " + new_slice
            await session.emit("file_stream_chunk", path=rel_p, chunk=new_slice)

    def get_tracked_paths(self) -> List[str]:
        return [s["rel_path"] for s in self._calls.values() if s.get("rel_path")]

