import os
import re
import json
import httpx
from typing import Any, Dict, List, Optional, Tuple
from adapters.adapter import Adapter
from .conversation_store import ConversationStore

LLAMA_API_BASE_URL = os.getenv("LLAMA_API_BASE_URL", "http://llama-cpp-server:8080")

class ContextCompactor:
    def __init__(
        self,
        default_max_ctx: int = 65536,
        trigger_ratio: float = 0.78,   # Start compacting at 78% capacity (~51.1k / 65.5k)
        target_ratio: float = 0.55,    # Aim to bring context down to 55% (~36.0k / 65.5k)
        hot_window_size: int = 4,      # Keep last 4 messages verbatim
        force: bool = False,
    ):
        self.default_max_ctx = int(os.getenv("MAX_CONTEXT_TOKENS", default_max_ctx))
        self.trigger_ratio = trigger_ratio
        self.target_ratio = target_ratio
        self.hot_window_size = hot_window_size

    @staticmethod
    def estimate_tokens(messages: List[Dict[str, Any]]) -> int:
        """Fast token estimator (~3.5 chars per token + per-message framing overhead)."""
        total_chars = 0
        for msg in messages:
            content = msg.get("content") or ""
            if isinstance(content, list):
                content = json.dumps(content)
            total_chars += len(str(content))
            if msg.get("tool_calls"):
                total_chars += len(json.dumps(msg["tool_calls"]))
            total_chars += 24  # Role & framing overhead
        return int(total_chars / 3.5)
    
    @classmethod
    async def count_tokens_exact(
        cls,
        messages: List[Dict[str, Any]],
        model_name: str,
    ) -> int:
        """
        Queries llama-cpp-server's /tokenize endpoint for exact GGUF token counts.
        Falls back to estimate_tokens() if the server is busy or unreachable.
        """
        if not messages:
            return 0

        serialized_parts: List[str] = []
        framing_overhead = 0
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content") or ""
            if isinstance(content, list):
                content = json.dumps(content, ensure_ascii=False)
            part = f"<|im_start|>{role}\n{content}"
            if msg.get("tool_calls"):
                part += f"\n{json.dumps(msg['tool_calls'], ensure_ascii=False)}"
            part += "<|im_end|>\n"
            serialized_parts.append(part)
            framing_overhead += 4  # Chat template special-token safety margin

        full_blob = "".join(serialized_parts)
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.post(
                    f"{LLAMA_API_BASE_URL}/tokenize",
                    json={
                        "model": model_name,
                        "content": full_blob,
                        "add_special": True,
                    },
                )
                if resp.status_code == 200:
                    tokens = resp.json().get("tokens", [])
                    return len(tokens) + framing_overhead
        except Exception as exc:
            print(f"[ARIA][Compactor] /tokenize fallback triggered: {exc}")

        return cls.estimate_tokens(messages)

    @staticmethod
    def sanitize_unfinished_output(text: str, max_turn_chars: int = 24000) -> Tuple[str, bool]:
        """
        Trims runaway or cut-off assistant output to a clean boundary
        (closed code fence, paragraph, or sentence) so broken syntax doesn't linger.
        Returns (cleaned_text, was_trimmed).
        """
        if not text:
            return text, False

        was_trimmed = False
        cleaned = text

        # 1. Cap runaway single-turn output
        if len(cleaned) > max_turn_chars:
            cleaned = cleaned[:max_turn_chars]
            was_trimmed = True

        # 2. Check for unclosed markdown code fence (```)
        fence_count = cleaned.count("```")
        if fence_count % 2 != 0:
            last_fence = cleaned.rfind("```")
            # Keep content before the unclosed fence if substantial, otherwise close it cleanly
            if last_fence > len(cleaned) * 0.4:
                cleaned = cleaned[:last_fence].rstrip()
            else:
                cleaned = cleaned.rstrip() + "\n```"
            was_trimmed = True

        # 3. If trimmed mid-sentence, snap back to the last clean newline or sentence ending
        if was_trimmed:
            last_break = max(
                cleaned.rfind("\n\n"),
                cleaned.rfind(".\n"),
                cleaned.rfind(". "),
                cleaned.rfind(";\n"),
            )
            if last_break > len(cleaned) * 0.5:
                cleaned = cleaned[: last_break + 1].rstrip()
            cleaned += "\n\n[Output trimmed at context boundary — continuing from saved state]"

        return cleaned, was_trimmed

    async def should_compact(self, history: List[Dict[str, Any]], model_name: str, max_ctx: Optional[int] = None,) -> bool:
        limit = max_ctx or self.default_max_ctx
        if len(history) <= self.hot_window_size + 2:
            return False
        current_tokens = await self.count_tokens_exact(history, model_name)
        return current_tokens >= int(limit * self.trigger_ratio)

    @staticmethod
    def _prune_stale_tool_outputs(
        middle_slice: List[Dict[str, Any]],
        max_tool_chars: int = 300,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """
        Stage 1: Replace large historical tool outputs with compact stubs.
        Returns (pruned_messages, pruned_count).
        """
        pruned_messages: List[Dict[str, Any]] = []
        pruned_count = 0

        # Map tool_call_id -> function name from preceding assistant tool_calls
        call_id_to_name: Dict[str, str] = {}
        for msg in middle_slice:
            if msg.get("role") == "assistant" and msg.get("tool_calls"):
                for tc in msg["tool_calls"]:
                    fn_name = tc.get("function", {}).get("name", "unknown_tool")
                    call_id_to_name[tc.get("id", "")] = fn_name

        for msg in middle_slice:
            if msg.get("role") == "tool":
                raw_content = str(msg.get("content") or "")
                if len(raw_content) > max_tool_chars:
                    tool_name = call_id_to_name.get(msg.get("tool_call_id", ""), "tool")
                    line_count = raw_content.count("\n") + 1
                    preview = raw_content[:140].replace("\n", " ").strip()
                    stub = (
                        f"[Tool output pruned: {tool_name} | {len(raw_content)} chars, "
                        f"{line_count} lines | Preview: {preview}...]"
                    )
                    pruned_messages.append({**msg, "content": stub})
                    pruned_count += 1
                    continue
            pruned_messages.append(msg)

        return pruned_messages, pruned_count

    @staticmethod
    async def _summarize_middle_history(
        middle_slice: List[Dict[str, Any]],
        model_name: str,
    ) -> str:
        """
        Stage 2: Condense older conversational turns into a high-signal state block.
        """
        transcript_lines: List[str] = []
        for msg in middle_slice:
            role = msg.get("role", "unknown").upper()
            content = str(msg.get("content") or "").strip()
            if msg.get("tool_calls"):
                names = [tc.get("function", {}).get("name", "tool") for tc in msg["tool_calls"]]
                content = f"{content} [Called tools: {', '.join(names)}]".strip()
            if content:
                # Cap individual lines fed to summarizer to avoid overloading summarizer prompt
                if len(content) > 2500:
                    content = content[:2500] + "... [truncated]"
                transcript_lines.append(f"{role}: {content}")

        transcript = "\n".join(transcript_lines)
        summarizer_prompt = [
            {
                "role": "system",
                "content": (
                    "You are a technical state-compaction engine. Compress the conversation log below "
                    "into a concise, high-density working memory checkpoint. Preserve:\n"
                    "1. Completed actions & verified facts\n"
                    "2. Exact file paths, table names, commands, and variable/function names\n"
                    "3. Key architectural decisions and user constraints\n"
                    "4. Active errors, blockers, or pending next steps\n"
                    "Output ONLY structured markdown bullet points. Do not add conversational filler."
                ),
            },
            {
                "role": "user",
                "content": f"Compact the following conversation history:\n\n{transcript}",
            },
        ]

        chunks: List[str] = []
        async for event in Adapter.call_llm_events(model_name, summarizer_prompt, tools=None):
            if event["type"] == "content":
                chunks.append(event["chunk"])

        summary = "".join(chunks).strip()
        return summary or "Previous turns compacted; continue from recent context."

    async def compact_if_needed(
        self,
        session_id: str,
        history: List[Dict[str, Any]],
        model_name: str,
        max_ctx: Optional[int] = None,
        user_id: str = "zakk",
        force: bool = False,
    ) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
        limit = max_ctx or self.default_max_ctx

        if len(history) <= self.hot_window_size + 2:
            return history, None

        before_tokens = await self.count_tokens_exact(history, model_name)

        if not force and before_tokens < int(limit * self.trigger_ratio):
            return history, None

        anchor = list(history[:2])
        hot_window = list(history[-self.hot_window_size :])
        middle = list(history[2 : -self.hot_window_size])

        # Prevent slicing between an assistant tool_calls turn and its tool responses
        while middle and hot_window and hot_window[0].get("role") == "tool":
            hot_window.insert(0, middle.pop())

        if not middle:
            return history, None

        # Stage 1: Prune stale tool outputs first
        pruned_middle, pruned_count = self._prune_stale_tool_outputs(middle)
        candidate_history = anchor + pruned_middle + hot_window
        after_prune_tokens = await self.count_tokens_exact(candidate_history, model_name)

        strategy = "tool_prune"
        final_history = candidate_history
        summary_text: Optional[str] = None

        # Stage 2: Run LLM summarization if still above target ratio, or if manually forced without tool savings
        if after_prune_tokens > int(limit * self.target_ratio) or (force and pruned_count == 0):
            summary_text = await self._summarize_middle_history(pruned_middle, model_name)
            checkpoint_pair = [
                {
                    "role": "user",
                    "content": f"<COMPACTED_CONTEXT_CHECKPOINT>\n{summary_text}\n</COMPACTED_CONTEXT_CHECKPOINT>",
                },
                {
                    "role": "assistant",
                    "content": "Context checkpoint loaded. Continuing from saved state.",
                },
            ]
            final_history = anchor + checkpoint_pair + hot_window
            strategy = "tool_prune+llm_summary"

        after_tokens = await self.count_tokens_exact(final_history, model_name)

        await ConversationStore.append_turn(
            session_id=session_id,
            role="system",
            content=json.dumps({
                "event": "context_compaction",
                "manual": force,
                "strategy": strategy,
                "max_ctx": limit,
                "before_tokens": before_tokens,
                "after_tokens": after_tokens,
                "pruned_tool_outputs": pruned_count,
                "summary": summary_text,
            }),
            model=model_name,
            user_id=user_id,
            source="aria-compactor",
        )

        stats = {
            "strategy": strategy,
            "max_ctx": limit,
            "before_tokens": before_tokens,
            "after_tokens": after_tokens,
            "tokens_saved": before_tokens - after_tokens,
            "pruned_tool_outputs": pruned_count,
        }
        return final_history, stats
