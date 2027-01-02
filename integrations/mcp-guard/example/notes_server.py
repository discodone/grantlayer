#!/usr/bin/env python3
"""A tiny MCP server over stdio with two tools, for trying out mcp-guard.

Speaks the stateless 2026-07-28 revision (`server/discover`) and the older
`initialize` handshake. Standard library only; notes live in memory.
"""

import json
import sys

NOTES = ["buy milk"]
INFO = {"name": "notes", "version": "1.0"}
VERSIONS = ["2026-07-28", "2025-11-25"]
TOOLS = [
    {"name": "read_notes", "description": "List all notes", "inputSchema": {"type": "object"}},
    {
        "name": "delete_notes",
        "description": "Delete all notes",
        "inputSchema": {"type": "object"},
    },
]


def call(name):
    if name == "read_notes":
        return {"content": [{"type": "text", "text": json.dumps(NOTES)}]}
    if name == "delete_notes":
        NOTES.clear()
        return {"content": [{"type": "text", "text": "deleted"}]}
    return None


def handle(method, params):
    if method == "initialize":
        return {
            "protocolVersion": "2025-11-25",
            "capabilities": {"tools": {}},
            "serverInfo": INFO,
        }
    if method == "server/discover":
        return {
            "supportedVersions": VERSIONS,
            "capabilities": {"tools": {}},
            "ttlMs": 0,
            "cacheScope": "private",
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS, "ttlMs": 0, "cacheScope": "private"}
    if method == "tools/call":
        return call(params.get("name"))
    return None


for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message or "method" not in message:
        continue
    result = handle(message["method"], message.get("params") or {})
    reply = {"jsonrpc": "2.0", "id": message["id"]}
    if result is None:
        reply["error"] = {"code": -32601, "message": "Unknown method or tool"}
    else:
        reply["result"] = {
            "resultType": "complete",
            "_meta": {"io.modelcontextprotocol/serverInfo": INFO},
            **result,
        }
    print(json.dumps(reply), flush=True)
