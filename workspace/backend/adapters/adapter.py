import json
import httpx
from config import settings
from mcp_manager import MCPToolManager

mcp_manager = MCPToolManager()

# Define a built-in tool so the LLM itself can decide when to pause and ask the user
CLARIFY_TOOL = {
    "type": "function",
    "function": {
        "name": "ask_clarification",
        "description": "Pause the current task to ask the user a clarifying question when requirements are ambiguous or missing.",
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "The clarifying question to ask the user."}
            },
            "required": ["question"],
        },
    },
}

LLAMA_SERVER_TOOL_NAMES = {
    "read_file",
    "file_glob_search",
    "grep_search",
    "exec_shell_command",
    "write_file",
    "edit_file",
    "get_info",
}

class Adapter:
    @staticmethod
    def get_client_for_model(model_name: str):
        for instance in settings.instances:
            if instance.name == model_name:
                return instance
        raise ValueError(f"Model {model_name} not found in config.")
    
    @staticmethod
    async def fetch_llama_server_tools(base_url: str) -> list[dict]:
        """Fetch native tools from llama-server's GET /tools endpoint."""
        root_url = base_url.rstrip("/").removesuffix("/v1")
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                resp = await client.get(f"{root_url}/tools")
                if resp.status_code == 200:
                    raw_tools = resp.json()
                    normalized = []
                    for t in raw_tools:
                        # llama-server wraps the OpenAI tool schema inside `definition`
                        if "definition" in t:
                            normalized.append(t["definition"])
                        elif "function" in t:
                            normalized.append(t)
                    return normalized
        except Exception as e:
            print(f"Warning: could not fetch llama-server tools: {e}")
        return []

    @staticmethod
    async def execute_llama_server_tool(
        model_name: str, tool_name: str, raw_arguments: str, cwd: str = "/ai-platform"
    ) -> str:
        instance = Adapter.get_client_for_model(model_name)
        root_url = instance.base_url.rstrip("/").removesuffix("/v1")

        try:
            args = json.loads(raw_arguments) if raw_arguments else {}
        except json.JSONDecodeError as e:
            return json.dumps({"error": f"Invalid JSON arguments: {e}"})

        # llama-server's tools.handle_post expects {"tool": name, "arguments": {...}, "cwd": cwd}
        # (or {"tool": name, "params": {...}} depending on build)
        payload = {
            "tool": tool_name,
            "arguments": args,
            "cwd": cwd,
        }
        print(f"[llama-server tool] POST {root_url}/tools -> {json.dumps(payload)}")

        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(f"{root_url}/tools", json=payload)

            # If this build expects "params" instead of "arguments"
            if resp.status_code == 400 and "not found" in resp.text:
                alt_payload = {"tool": tool_name, "params": args, "cwd": cwd}
                resp = await client.post(f"{root_url}/tools", json=alt_payload)

            if resp.status_code != 200:
                return json.dumps({
                    "error": f"llama-server POST {root_url}/tools returned {resp.status_code}: {resp.text} (sent args={args})"
                })

            data = resp.json()
            if isinstance(data, dict):
                return str(
                    data.get("output")
                    or data.get("result")
                    or data.get("content")
                    or json.dumps(data)
                )
            return resp.text


    @staticmethod
    async def call_llm_events(model_name: str, messages: list[dict], tools: list[dict] | None = None):
        instance = Adapter.get_client_for_model(model_name)
        url = f"{instance.base_url}/chat/completions"

        # Merge CLARIFY_TOOL + MCP tools + llama-server native tools + extra passed tools (deduplicated)
        server_tools = await Adapter.fetch_llama_server_tools(instance.base_url)
        candidate_tools = [CLARIFY_TOOL] + mcp_manager.openai_tools + server_tools + (tools or [])

        seen_names: set[str] = set()
        active_tools: list[dict] = []
        for t in candidate_tools:
            name = t.get("function", {}).get("name")
            if name and name not in seen_names:
                seen_names.add(name)
                active_tools.append(t)

        print("Sending tools to LLM:", [t["function"]["name"] for t in active_tools])

        payload = {
            "model": instance.model_id,
            "messages": messages,
            "tools": active_tools,
            "temperature": instance.temperature,
            "top_p": instance.top_p,
            "stream": True,
        }

        tool_buffers: dict[int, dict] = {}

        async with httpx.AsyncClient(timeout=None) as client:
            async with client.stream("POST", url, json=payload) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line or not line.startswith("data: "):
                        continue
                    data_str = line[len("data: "):].strip()
                    if data_str == "[DONE]":
                        break

                    delta = (
                        json.loads(data_str)
                        .get("choices", [{}])[0]
                        .get("delta", {})
                    )

                    # 1. Reasoning / Thinking stream
                    if delta.get("reasoning_content"):
                        yield {"type": "reasoning", "chunk": delta["reasoning_content"]}

                    # 2. Normal assistant text stream
                    if delta.get("content"):
                        yield {"type": "content", "chunk": delta["content"]}

                    # 3. Accumulate streamed tool call chunks
                    for tc in delta.get("tool_calls", []):
                        idx = tc["index"]
                        if idx not in tool_buffers:
                            tool_buffers[idx] = {
                                "id": tc.get("id", ""),
                                "name": tc.get("function", {}).get("name", ""),
                                "arguments": "",
                            }
                        if tc.get("function", {}).get("arguments"):
                            tool_buffers[idx]["arguments"] += tc["function"]["arguments"]

        # 4. Yield completed tool calls after stream finishes
        for tc in tool_buffers.values():
            yield {"type": "tool_call", "tool_call": tc}


"""
    @staticmethod
    async def call_llm(model_name: str, prompt: str, stream: bool = True):
        instance = Adapter.get_client_for_model(model_name)
        url = f"{instance.base_url}/chat/completions"

        payload = {
            "model": instance.model_id,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": instance.temperature,
            "top_p": instance.top_p,
            "stream": stream,
        }

        async with httpx.AsyncClient(timeout=None) as client:
            if stream:
                async with client.stream("POST", url, json=payload) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if not line or not line.startswith("data: "):
                            continue
                        data_str = line[len("data: "):].strip()
                        if data_str == "[DONE]":
                            break
                        chunk_json = json.loads(data_str)
                        content = (
                            chunk_json.get("choices", [{}])[0]
                            .get("delta", {})
                            .get("content")
                        )
                        if content:
                            yield content
            else:
                response = await client.post(url, json=payload)
                response.raise_for_status()
                yield response.json()["choices"][0]["message"]["content"]
"""