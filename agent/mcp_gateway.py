import os
from contextlib import asynccontextmanager
from fastapi import FastAPI
from pydantic import BaseModel
from workspace.backend.mcp_manager import MCPToolManager

mcp_manager = MCPToolManager()

@asynccontextmanager
async def lifespan(app: FastAPI):
    await mcp_manager.startup()
    yield
    await mcp_manager.shutdown()

app = FastAPI(lifespan=lifespan)

class ToolCallRequest(BaseModel):
    name: str
    arguments: str = "{}"

@app.get("/tools")
async def list_tools():
    return {
        "tools": mcp_manager.openai_tools,
        "tool_to_server": mcp_manager.tool_to_server,
        "tool_names": list(mcp_manager.tool_to_server.keys()),
    }

@app.post("/execute")
async def execute_tool(req: ToolCallRequest):
    result = await mcp_manager.execute_tool(req.name, req.arguments)
    return {"result": result}
