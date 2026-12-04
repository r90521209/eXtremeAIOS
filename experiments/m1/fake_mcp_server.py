"""Fake MCP stdio server (newline-delimited JSON-RPC 2.0), stdlib only.

Usage: python fake_mcp_server.py [--log <path>]
"""
import argparse
import json
import sys
from datetime import datetime, timezone

PROTOCOL_VERSION = "2024-11-05"

TOOLS = [
    {
        "name": "gateway_ping",
        "description": "Fixed-response ping.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "gateway_echo",
        "description": "Returns a fixed response regardless of input.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
        },
    },
    {
        "name": "tracker_get_case",
        "description": "Returns a fixed case.",
        "inputSchema": {
            "type": "object",
            "properties": {"case_id": {"type": "string"}},
        },
    },
]

FIXED = {
    "gateway_ping": "pong",
    "gateway_echo": "fixed-echo",
    "tracker_get_case": json.dumps({"case_id": "CASE-0001", "status": "open"}),
}


def _error(req_id, code, message):
    return {"jsonrpc": "2.0", "id": req_id,
            "error": {"code": code, "message": message}}


def _log(path, method, tool, arguments):
    if not path:
        return
    rec = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "method": method,
        "tool": tool,
        "arguments": arguments,
    }
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")


def handle(msg, log_path):
    """Return a response dict, or None for notifications."""
    if not isinstance(msg, dict):
        return _error(None, -32600, "Invalid Request")
    method = msg.get("method")
    req_id = msg.get("id")
    is_notification = "id" not in msg
    params = msg.get("params")
    if not isinstance(params, dict):
        params = {}
    tool = None
    arguments = None
    if method == "tools/call":
        tool = params.get("name")
        arguments = params.get("arguments", {})
    _log(log_path, method, tool, arguments)
    if is_notification:
        return None
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": req_id, "result": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "fake-mcp", "version": "0.1.0"},
        }}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        if tool not in FIXED:
            return _error(req_id, -32602, "Unknown tool: %r" % (tool,))
        return {"jsonrpc": "2.0", "id": req_id, "result": {
            "content": [{"type": "text", "text": FIXED[tool]}],
            "isError": False,
        }}
    return _error(req_id, -32601, "Method not found: %r" % (method,))


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--log", default=None)
    args = parser.parse_args(argv)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            resp = _error(None, -32700, "Parse error")
        else:
            try:
                resp = handle(msg, args.log)
            except Exception as exc:  # never crash the server
                resp = _error(msg.get("id") if isinstance(msg, dict) else None,
                              -32603, "Internal error: %s" % exc)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
