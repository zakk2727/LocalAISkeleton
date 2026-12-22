import json
from urllib.parse import quote
import httpx
from config import settings
from mcp_manager import MCPToolManager

mcp_manager = MCPToolManager()

# Built-in tool allowing the LLM to pause and ask the user a clarifying question
CLARIFY_TOOL = {
    "type": "function",
    "function": {
        "name": "ask_clarification",
        "description": "Pause the current task to ask the user a clarifying question when requirements are ambiguous or missing.",
        "parameters": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "The clarifying question to ask the user.",
                }
            },
            "required": ["question"],
        },
    },
}

_SLOT_CTX_CACHE: dict[str, int] = {}

class Adapter:
    @staticmethod
    def get_client_for_model(model_name: str):
        for instance in settings.instances:
            if instance.name == model_name:
                return instance
        raise ValueError(f"Model {model_name} not found in config.")

    @staticmethod
    def _root_url(base_url: str) -> str:
        return base_url.rstrip("/").removesuffix("/v1")

    @staticmethod
    def get_realtime_ws_url(model_name: str, transcription_only: bool = False) -> str:
        """Build the llama-cpp-server /v1/realtime WebSocket URL for router mode."""
        instance = Adapter.get_client_for_model(model_name)
        root = Adapter._root_url(instance.base_url)
        ws_root = root.replace("https://", "wss://").replace("http://", "ws://")
        encoded_model = quote(instance.model_id, safe="")
        query = f"model={encoded_model}"
        if transcription_only:
            query += "&intent=transcription"
        return f"{ws_root}/v1/realtime?{query}"

    @staticmethod
    async def get_slot_ctx_size(
        model_name: str,
        headroom_ratio: float = 0.85,
        force_refresh: bool = False,
    ) -> int:
        """
        Resolve the true per-slot context window from llama-cpp-server's /slots
        or /props endpoints so ContextCompactor compacts before slot overflow.
        """
        instance = Adapter.get_client_for_model(model_name)
        cache_key = f"{instance.base_url}::{instance.model_id}"
        if not force_refresh and cache_key in _SLOT_CTX_CACHE:
            return int(_SLOT_CTX_CACHE[cache_key] * headroom_ratio)

        root = Adapter._root_url(instance.base_url)
        encoded_model = quote(instance.model_id, safe="")
        raw_slot_ctx: int | None = None

        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                # 1. Preferred: GET /slots returns exact per-slot n_ctx
                slots_resp = await client.get(f"{root}/slots?model={encoded_model}")
                if slots_resp.status_code == 200:
                    slots = slots_resp.json()
                    if isinstance(slots, list) and slots:
                        n_ctx = slots[0].get("n_ctx")
                        if isinstance(n_ctx, int) and n_ctx > 0:
                            raw_slot_ctx = n_ctx

                # 2. Fallback: GET /props returns default_generation_settings.n_ctx
                if raw_slot_ctx is None:
                    props_resp = await client.get(f"{root}/props?model={encoded_model}")
                    if props_resp.status_code == 200:
                        props = props_resp.json()
                        n_ctx = props.get("default_generation_settings", {}).get("n_ctx")
                        if isinstance(n_ctx, int) and n_ctx > 0:
                            raw_slot_ctx = n_ctx
        except Exception as e:
            print(f"Warning: could not query per-slot n_ctx for {model_name}: {e}")

        if raw_slot_ctx is None:
            # Fallback to configured max_ctx (or 43776 default for 131072 / 3 slots)
            raw_slot_ctx = getattr(instance, "max_ctx", 43776) or 43776

        _SLOT_CTX_CACHE[cache_key] = raw_slot_ctx
        return max(4096, int(raw_slot_ctx * headroom_ratio))

    @staticmethod
    async def stop_reasoning(model_name: str, completion_id: str) -> bool:
        """
        Force an in-flight chat completion to end its reasoning block immediately
        via POST /v1/chat/completions/control so the model transitions to output.
        """
        if not completion_id:
            return False

        instance = Adapter.get_client_for_model(model_name)
        root = Adapter._root_url(instance.base_url)
        control_url = f"{root}/v1/chat/completions/control"

        payload = {
            "id": completion_id,
            "action": "reasoning_end",
            "model": instance.model_id,
        }

        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.post(control_url, json=payload)
                if resp.status_code == 200:
                    data = resp.json()
                    return bool(data.get("success", False))
        except Exception as e:
            print(f"Warning: reasoning_end control failed for {completion_id}: {e}")
        return False

    @staticmethod
    async def call_llm_events(
        model_name: str,
        messages: list[dict],
        tools: list[dict] | None = None,
        allow_default_tools: bool = True,
        reasoning_control: bool = True,
        reasoning_effort: str | None = None,
        id_slot: int = -1,
    ):
        instance = Adapter.get_client_for_model(model_name)
        url = f"{instance.base_url.rstrip('/')}/chat/completions"

        if allow_default_tools:
            candidate_tools = [CLARIFY_TOOL] + mcp_manager.openai_tools + (tools or [])
        else:
            candidate_tools = list(tools or [])

        seen_names: set[str] = set()
        active_tools: list[dict] = []
        for t in candidate_tools:
            name = t.get("function", {}).get("name")
            if name and name not in seen_names:
                seen_names.add(name)
                active_tools.append(t)

                payload: dict = {
            "model": instance.model_id,
            "messages": messages,
            "temperature": instance.temperature,
            "top_p": instance.top_p,
            "stream": True,
            "reasoning_control": reasoning_control,
            "cache_prompt": True,
        }
        if reasoning_effort:
            effort_val = reasoning_effort.strip().lower()
            payload["reasoning_effort"] = effort_val
            if effort_val == "none":
                payload["chat_template_kwargs"] = {"enable_thinking": False}
        if active_tools:
            payload["tools"] = active_tools
        if id_slot >= 0:
            payload["id_slot"] = id_slot

        tool_buffers: dict[int, dict] = {}
        emitted_completion_id = False

        async with httpx.AsyncClient(timeout=None) as client:
            async with client.stream("POST", url, json=payload) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line or not line.startswith("data: "):
                        continue
                    data_str = line[len("data: ") :].strip()
                    if data_str == "[DONE]":
                        break

                    chunk_obj = json.loads(data_str)

                    # 0. Emit completion ID once so caller can invoke stop_reasoning()
                    comp_id = chunk_obj.get("id")
                    if comp_id and not emitted_completion_id:
                        emitted_completion_id = True
                        yield {"type": "stream_started", "completion_id": comp_id}

                    # Emit exact server token accounting when present on final chunk
                    timings = chunk_obj.get("timings")
                    if timings:
                        total_ctx = (
                            timings.get("prompt_n", 0)
                            + timings.get("cache_n", 0)
                            + timings.get("predicted_n", 0)
                        )
                        yield {
                            "type": "timings",
                            "timings": timings,
                            "total_context_tokens": total_ctx,
                        }

                    choices = chunk_obj.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta", {})

                    # 1. Reasoning / Thinking stream
                    if delta.get("reasoning_content"):
                        yield {"type": "reasoning", "chunk": delta["reasoning_content"]}

                    # 2. Normal assistant text stream
                    if delta.get("content"):
                        yield {"type": "content", "chunk": delta["content"]}

                    # 3. Accumulate and stream tool call chunks in real time
                    for tc in delta.get("tool_calls", []):
                        idx = tc["index"]
                        fn_name = tc.get("function", {}).get("name", "")
                        fn_args = tc.get("function", {}).get("arguments", "")

                        if idx not in tool_buffers:
                            tool_buffers[idx] = {
                                "id": tc.get("id", ""),
                                "name": fn_name,
                                "arguments": "",
                            }
                        elif fn_name and not tool_buffers[idx]["name"]:
                            tool_buffers[idx]["name"] = fn_name

                        if fn_args:
                            tool_buffers[idx]["arguments"] += fn_args

                        if fn_name or fn_args:
                            yield {
                                "type": "tool_call_delta",
                                "index": idx,
                                "name": fn_name,
                                "arguments_delta": fn_args,
                            }
        # 4. Yield completed tool calls after stream finishes
        for tc in tool_buffers.values():
            yield {"type": "tool_call", "tool_call": tc}

