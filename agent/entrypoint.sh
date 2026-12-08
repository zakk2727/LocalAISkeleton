#!/bin/sh
set -e

echo "[Sandbox Entrypoint] Starting Python 3.14.4 MCP Gateway on port 8090..."
/opt/mcp-venv/bin/python -m uvicorn agent.mcp_gateway:app \
    --host 0.0.0.0 \
    --port 8090 \
    --log-level info &
PID_MCP=$!

cleanup() {
    echo "[Sandbox Entrypoint] Stopping MCP Gateway (PID $PID_MCP)..."
    kill -TERM "$PID_MCP" 2>/dev/null || true
}
trap cleanup INT TERM EXIT

# Hand off foreground execution to open-terminal's native server
echo "[Sandbox Entrypoint] Handing over to open-terminal..."
if [ "$#" -gt 0 ]; then
    exec "$@"
else
    exec open-terminal run --host 0.0.0.0 --port 8000
fi
