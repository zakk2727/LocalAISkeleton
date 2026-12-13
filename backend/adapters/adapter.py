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

_SERVER_TOOLS_CACHE: dict[str, list[dict]] = {}

class Adapter:
    @staticmethod
    def get_client_for_model(model_name: str):
        for instance in settings.instances:
            if instance.name == model_name:
                return instance
        raise ValueError(f"Model {model_name} not found in config.")
    
    @staticmethod    
    async def fetch_llama_server_tools(base_url: str, force_refresh: bool = False) -> list[dict]:
        """Fetch native tools from llama-server's GET /tools endpoint (cached per base_url)."""
        root_url = base_url.rstrip("/").removesuffix("/v1")
        if not force_refresh and root_url in _SERVER_TOOLS_CACHE:
            return _SERVER_TOOLS_CACHE[root_url]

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
                    if normalized:
                        _SERVER_TOOLS_CACHE[root_url] = normalized
                    return normalized
        except Exception as e:
            print(f"Warning: could not fetch llama-server tools: {e}")
        return _SERVER_TOOLS_CACHE.get(root_url, [])

    @staticmethod
    async def execute_llama_server_tool(
        model_name: str, tool_name: str, raw_arguments: str, cwd: str = "/ai-platform"
    ) -> str:
        import asyncio

        try:
            args = json.loads(raw_arguments) if raw_arguments else {}
        except json.JSONDecodeError as e:
            return json.dumps({"error": f"Invalid JSON arguments: {e}"})

        # Execute the 7 native file/shell tools inside `open-terminal` at /ai-platform
        runner_script = r"""
import fnmatch, json, os, re, subprocess, sys

tool = sys.argv[1]
args = json.loads(sys.argv[2])
cwd = sys.argv[3]

def resolve_path(p):
    if not p:
        return cwd
    return p if os.path.isabs(p) else os.path.normpath(os.path.join(cwd, p))

try:
    if tool == "read_file":
        path = resolve_path(args.get("file_path") or args.get("path"))
        offset = int(args.get("offset") or args.get("start_line") or 1)
        limit = int(args.get("limit") or args.get("num_lines") or 500)
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        start = max(0, offset - 1)
        end = start + limit
        numbered = [f"{i+1}: {line}" for i, line in enumerate(lines[start:end], start=start)]
        print("".join(numbered) or "(empty file)")

    elif tool == "write_file":
        path = resolve_path(args.get("file_path") or args.get("path"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        content = args.get("content", "")
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        print(f"Wrote {len(content)} bytes to {path}")

    elif tool == "edit_file":
        path = resolve_path(args.get("file_path") or args.get("path"))
        old_str = args.get("old_string") or args.get("old_text") or ""
        new_str = args.get("new_string") or args.get("new_text") or ""
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
        if old_str not in text:
            print(json.dumps({"error": f"old_string not found in {path}"}))
            sys.exit(0)
        updated = text.replace(old_str, new_str, 1)
        with open(path, "w", encoding="utf-8") as f:
            f.write(updated)
        print(f"Edited {path}")

    elif tool == "file_glob_search":
        base = resolve_path(args.get("path") or args.get("directory"))
        pattern = args.get("pattern") or args.get("glob") or "*"
        matches = []
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in {".git", "node_modules", "__pycache__", ".venv"}]
            for name in files:
                full = os.path.join(root, name)
                rel = os.path.relpath(full, base)
                if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(rel, pattern):
                    matches.append(full)
        print("\n".join(sorted(matches)[:500]) or "No matches found.")

    elif tool == "grep_search":
        base = resolve_path(args.get("path") or args.get("directory"))
        pattern = args.get("pattern") or args.get("query") or ""
        regex = re.compile(pattern)
        hits = []
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in {".git", "node_modules", "__pycache__", ".venv"}]
            for name in files:
                full = os.path.join(root, name)
                try:
                    with open(full, "r", encoding="utf-8", errors="ignore") as f:
                        for idx, line in enumerate(f, 1):
                            if regex.search(line):
                                hits.append(f"{full}:{idx}: {line.rstrip()}")
                                if len(hits) >= 200:
                                    break
                except OSError:
                    pass
                if len(hits) >= 200:
                    break
            if len(hits) >= 200:
                break
        print("\n".join(hits) or "No matches found.")

    elif tool == "exec_shell_command":
        cmd = args.get("command") or args.get("cmd") or ""
        work_dir = resolve_path(args.get("cwd"))
        proc = subprocess.run(
            cmd, shell=True, cwd=work_dir, capture_output=True, text=True, timeout=60
        )
        out = (proc.stdout or "") + (f"\n[stderr]\n{proc.stderr}" if proc.stderr else "")
        print(out.strip() or f"(exit code {proc.returncode})")

    elif tool == "get_info":
        print(json.dumps({
            "container": "open-terminal",
            "cwd": cwd,
            "python": sys.version,
            "platform": sys.platform,
        }))

    else:
        print(json.dumps({"error": f"Unsupported sandbox tool: {tool}"}))
except Exception as exc:
    print(json.dumps({"error": str(exc)}))
"""

        proc = await asyncio.create_subprocess_exec(
            "docker", "exec", "-i", "-w", cwd, "-e", "PYTHONPATH=/ai-platform",
            "open-terminal", "python3", "-c", runner_script,
            tool_name, json.dumps(args), cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        out_text = stdout.decode("utf-8", errors="replace").strip()
        err_text = stderr.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0 and not out_text:
            return json.dumps({"error": err_text or f"docker exec failed with code {proc.returncode}"})
        return out_text or err_text or json.dumps({"status": "ok"})


    @staticmethod
    async def call_llm_events(
        model_name: str,
        messages: list[dict],
        tools: list[dict] | None = None,
        allow_default_tools: bool = True,
    ):
        instance = Adapter.get_client_for_model(model_name)
        url = f"{instance.base_url}/chat/completions"

        server_tools = await Adapter.fetch_llama_server_tools(instance.base_url)
        if allow_default_tools:
            candidate_tools = [CLARIFY_TOOL] + mcp_manager.openai_tools + server_tools + (tools or [])
        else:
            candidate_tools = (tools or []) + server_tools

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
