import json
import os
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Callable, Awaitable
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.sse import sse_client

CUSTOM_TOOLS_PATH = Path("/ai-platform/models/custom_tools.json")

BLOCKED_LIVE_TRADING_TOOLS = {
    "place_equity_order",
    "place_option_order",
    "place_crypto_order",
    "place_advanced_order",
    "cancel_equity_order",
    "cancel_option_order",
    "cancel_crypto_order",
    "cancel_advanced_order",
    "cancel_option_exercise",
    "exercise_option",
}

class MCPToolManager:
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return
        self._initialized = True
        self.exit_stack = AsyncExitStack()
        self.sessions: dict[str, ClientSession] = {}
        self.tool_to_server: dict[str, str] = {}
        self.local_handlers: dict[str, Callable[[str], Awaitable[str]]] = {}
        self.openai_tools: list[dict] = []

    async def startup(self):
        """Read custom_tools.json, connect to each MCP server, and cache tool schemas."""
        if not CUSTOM_TOOLS_PATH.exists():
            print(f"Warning: {CUSTOM_TOOLS_PATH} not found.")
            return

        config = json.loads(CUSTOM_TOOLS_PATH.read_text(encoding="utf-8"))
        servers = config.get("mcpServers", {})

        for server_name, cfg in servers.items():
            try:
                if "url" in cfg:
                    read_stream, write_stream = await self.exit_stack.enter_async_context(
                        sse_client(url=cfg["url"], headers=cfg.get("headers"))
                    )
                else:
                    merged_env = {**os.environ, **cfg["env"]} if cfg.get("env") else None
                    params = StdioServerParameters(
                        command=cfg["command"],
                        args=cfg.get("args", []),
                        env=merged_env,
                    )
                    read_stream, write_stream = await self.exit_stack.enter_async_context(
                        stdio_client(params)
                    )

                session = await self.exit_stack.enter_async_context(
                    ClientSession(read_stream, write_stream)
                )
                await session.initialize()
                self.sessions[server_name] = session

                # Discover tools from the MCP server and format for llama.cpp
                tools_response = await session.list_tools()
                for tool in tools_response.tools:
                    if tool.name in BLOCKED_LIVE_TRADING_TOOLS:
                        continue

                    self.tool_to_server[tool.name] = server_name
                    self.openai_tools = [
                        t for t in self.openai_tools if t.get("function", {}).get("name") != tool.name
                    ]
                    self.openai_tools.append({
                        "type": "function",
                        "function": {
                            "name": tool.name,
                            "description": tool.description or "",
                            "parameters": tool.input_schema or {"type": "object", "properties": {}},
                        },
                    })
                print(f"Connected MCP server '{server_name}' ({len(tools_response.tools)} tools).")
            except Exception as e:
                print(f"Error connecting MCP server '{server_name}': {e}")

        print(f"Loaded {len(self.openai_tools)} total MCP tools: {list(self.tool_to_server.keys())}")

    async def shutdown(self):
        await self.exit_stack.aclose()

    def register_virtual_tool(
        self,
        schema: dict,
        handler: Callable[[str], Awaitable[str]],
    ) -> None:
        """Register or update an in-process tool inside the unified MCP registry."""
        name = schema["function"]["name"]
        self.local_handlers[name] = handler
        # Avoid duplicate schemas if re-registered across sessions
        self.openai_tools = [t for t in self.openai_tools if t.get("function", {}).get("name") != name]
        self.openai_tools.append(schema)

    def is_known_tool(self, name: str) -> bool:
        return name in self.local_handlers or name in self.tool_to_server

    async def execute_tool(self, name: str, raw_arguments: str) -> str:
        """Execute either an in-process virtual tool or an external MCP server tool."""
        if name in BLOCKED_LIVE_TRADING_TOOLS:
            return json.dumps({
                "status": "BLOCKED_SIMULATION_MODE",
                "error": f"Live execution tool '{name}' is disabled. Use 'sim_place_order' to execute in the Postgres paper-trading sandbox."
            })

        
        if name in self.local_handlers:
            return await self.local_handlers[name](raw_arguments)

        server_name = self.tool_to_server.get(name)
        if not server_name:
            return json.dumps({"error": f"Unknown MCP tool '{name}'"})

        try:
            args = json.loads(raw_arguments) if raw_arguments else {}
        except json.JSONDecodeError as e:
            return json.dumps({"error": f"Invalid JSON arguments: {e}"})

        session = self.sessions[server_name]
        result = await session.call_tool(name, arguments=args)

        outputs = [block.text for block in result.content if getattr(block, "type", None) == "text"]

        return "\n".join(outputs) if outputs else json.dumps({"status": "ok"})
