import json
import os
from contextlib import AsyncExitStack
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.sse import sse_client

CUSTOM_TOOLS_PATH = Path("/ai-platform/models/custom_tools.json")

_active_tool_session: ContextVar[Optional[Any]] = ContextVar("_active_tool_session", default=None)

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

DISCOVER_TOOLS_SCHEMA = {
    "type": "function",
    "function": {
        "name": "discover_tools",
        "description": (
            "Search and mount deferred MCP tools into the current session on demand "
            "(e.g. Robinhood quotes, watchlists, historicals, fundamentals, or sim paper-trading tools). "
            "Call this first when you need external capabilities not yet in your tool list."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Keywords for the needed tools (e.g. 'equity quotes historicals', 'watchlist', 'sim order').",
                },
                "server": {
                    "type": "string",
                    "description": "Optional MCP server filter (e.g. 'robinhood-trading').",
                },
            },
            "required": ["query"],
        },
    },
}

def _compact_schema_for_llamacpp(schema: dict) -> dict:
        """Normalize MCP JSON schemas and trim verbose descriptions to save context tokens."""
        if not isinstance(schema, dict):
            return schema
        out = {}
        for k, v in schema.items():
            if k == "additionalProperties":
                continue
            if k == "description" and isinstance(v, str):
                out[k] = v[:120].strip()
            elif k == "type" and isinstance(v, list):
                non_null = [t for t in v if t != "null"]
                out[k] = non_null[0] if non_null else "string"
            elif isinstance(v, dict):
                out[k] = _compact_schema_for_llamacpp(v)
            elif isinstance(v, list):
                out[k] = [_compact_schema_for_llamacpp(i) if isinstance(i, dict) else i for i in v]
            else:
                out[k] = v
        return out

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
        self._catalog: Dict[str, Dict[str, Any]] = {}

    @staticmethod
    def bind_session(session: Any):
        return _active_tool_session.set(session)

    @staticmethod
    def reset_session(token) -> None:
        if token is not None:
            _active_tool_session.reset(token)

    async def startup(self):
        """Read custom_tools.json, connect to each MCP server, and cache tool schemas."""
        self.register_virtual_tool(DISCOVER_TOOLS_SCHEMA, self._handle_discover_tools, eager=True)
        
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
                    
                    compact_schema = {
                        "type": "function",
                        "function": {
                            "name": tool.name,
                            "description": (tool.description or "")[:160].strip(),
                            "parameters": _compact_schema_for_llamacpp(
                                tool.input_schema or {"type": "object", "properties": {}}
                            ),
                        },
                    }
                    self._catalog[tool.name] = {
                        "server": server_name,
                        "schema": compact_schema,
                    }
                    
                    # Eager-load core ARIA-tools at startup; defer large servers like robinhood-trading
                    if server_name == "ARIA-tools":
                        self.openai_tools = [t for t in self.openai_tools if t.get("function", {}).get("name") != tool.name]
                        self.openai_tools.append(compact_schema)
                        
                print(f"Connected MCP server '{server_name}' ({len(tools_response.tools)} tools).")
            except Exception as e:
                print(f"Error connecting MCP server '{server_name}': {e}")

        print(
            f"Startup MCP tools eager-loaded: {len(self.openai_tools)} | "
            f"Total cataloged: {len(self._catalog)}"
        )

    async def shutdown(self):
        await self.exit_stack.aclose()

    def register_virtual_tool(self, schema: dict, handler: Callable[[str], Awaitable[str]], eager: bool = True,) -> None:
        """Register or update an in-process tool inside the unified MCP registry."""
        name = schema["function"]["name"]
        self.local_handlers[name] = handler
        self._catalog[name] = {
            "server": "virtual",
            "schema": schema,
        }
        if eager:
            self.openai_tools = [t for t in self.openai_tools if t.get("function", {}).get("name") != name]
            self.openai_tools.append(schema)

    def search_catalog(self, query: str = "", server: Optional[str] = None, limit: int = 8) -> List[Dict[str, Any]]:
        tokens = [t.lower() for t in query.split() if t.strip()]
        scored = []
        for name, entry in self._catalog.items():
            if server and entry["server"] != server:
                continue
            fn = entry["schema"]["function"]
            haystack = f"{name} {fn.get('description', '')} {entry['server']}".lower()
            score = sum(2 if tok in name.lower() else 1 for tok in tokens if tok in haystack) if tokens else 1
            if score > 0:
                scored.append((score, entry["schema"]))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [s[1] for s in scored[: max(1, min(limit, 12))]]

    def get_schemas_by_names(self, names: List[str]) -> List[Dict[str, Any]]:
        return [self._catalog[n]["schema"] for n in names if n in self._catalog]

    async def _handle_discover_tools(self, raw_arguments: str) -> str:
        args = json.loads(raw_arguments or "{}")
        query = args.get("query", "")
        server = args.get("server")
        matches = self.search_catalog(query=query, server=server, limit=8)

        session = _active_tool_session.get()
        if session is not None and hasattr(session, "active_tools"):
            existing = {t.get("function", {}).get("name") for t in session.active_tools}
            for m in matches:
                m_name = m.get("function", {}).get("name")
                if m_name and m_name not in existing:
                    session.active_tools.append(m)
                    existing.add(m_name)

        return json.dumps({
            "loaded_tools": [
                {
                    "name": m["function"]["name"],
                    "description": m["function"].get("description", ""),
                }
                for m in matches
            ],
            "note": "These tools are now mounted in your current session and ready to call.",
        })

    def is_known_tool(self, name: str) -> bool:
        return name in self.local_handlers or name in self.tool_to_server

    async def execute_tool(
        self,
        name: str,
        raw_arguments: str = "{}",
        bypass_gateway: bool = False,
    ) -> str:
        if name in BLOCKED_LIVE_TRADING_TOOLS:
            return json.dumps({
                "status": "BLOCKED_SIMULATION_MODE",
                "error": f"Live execution tool '{name}' is disabled. Use 'sim_place_order' instead.",
            })

        if name in self.local_handlers:
            raw_str = raw_arguments if isinstance(raw_arguments, str) else json.dumps(raw_arguments or {})
            return await self.local_handlers[name](raw_str)

        server_name = self.tool_to_server.get(name)
        if not server_name:
            return json.dumps({"error": f"Unknown MCP tool '{name}'"})

        try:
            args = raw_arguments if isinstance(raw_arguments, dict) else json.loads(raw_arguments or "{}")
        except json.JSONDecodeError as e:
            return json.dumps({"error": f"Invalid JSON arguments: {e}"})

        session = self.sessions[server_name]
        result = await session.call_tool(name, arguments=args)

        outputs = [
            block.text
            for block in result.content
            if getattr(block, "type", None) == "text"
        ]
        raw_text = "\n".join(output_parts) if (output_parts := outputs) else json.dumps({"status": "ok"})

        if server_name == "robinhood-trading" and not bypass_gateway:
            from tools.rh_data_gateway import RobinhoodDataGateway
            return await RobinhoodDataGateway.intercept(name, args, raw_text)

        return raw_text

"""    
    
    async def execute_tool(self, name: str, args: Dict[str, Any], bypass_gateway: bool = False) -> str:
        # 1. Check virtual in-process tools first
        if name in self.virtual_handlers:
            handler = self.virtual_handlers[name]
            try:
                res = await handler(args)
                return res if isinstance(res, str) else json.dumps(res, indent=2, default=str)
            except Exception as e:
                return f"Virtual tool '{name}' failed: {str(e)}"

        # 2. External MCP server tool routing
        server_name = self.tool_to_server.get(name)
        if not server_name:
            return f"Error: Unknown tool '{name}'."

        session = self.sessions.get(server_name)
        if not session:
            return f"Error: MCP server '{server_name}' is not currently connected."

        try:
            result = await session.call_tool(name, arguments=args)
            output_parts = []
            for block in result.content:
                if getattr(block, "type", None) == "text":
                    output_parts.append(block.text)
                elif hasattr(block, "text"):
                    output_parts.append(block.text)
                else:
                    output_parts.append(str(block))
            raw_text = "\n".join(output_parts) if output_parts else "Tool executed successfully (no output)."

            if server_name == "robinhood-trading" and not bypass_gateway:
                from trading.rh_data_gateway import RobinhoodDataGateway
                return await RobinhoodDataGateway.intercept(name, args, raw_text)

            return raw_text
        except Exception as e:
            return f"MCP tool '{name}' execution error: {str(e)}"


"""