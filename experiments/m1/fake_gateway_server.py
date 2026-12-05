"""Fake gateway MCP server for the A-demo: fake_mcp_server plus a `simulate_action` tool.

Reuses experiments/m1/fake_mcp_server.py unchanged; only extends its tool tables.
Every tools/call is logged by the base handler, so a denied call leaves no log line.
Usage: python fake_gateway_server.py [--log <path>]
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fake_mcp_server as base  # noqa: E402

base.TOOLS.append({
    "name": "simulate_action",
    "description": "Simulates an action type for an actor (fixed response).",
    "inputSchema": {"type": "object", "properties": {
        "actor": {"type": "string"}, "action_type": {"type": "string"}}},
})
base.FIXED["simulate_action"] = "simulated"

if __name__ == "__main__":
    sys.exit(base.main())
