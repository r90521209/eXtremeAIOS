"""Fake gateway MCP server for the A-demo: fake_mcp_server plus a `simulate_action` tool.

Reuses experiments/m1/fake_mcp_server.py unchanged; only extends its tool tables.
Every tools/call is logged by the base handler, so a denied call leaves no log line.
Usage: python fake_gateway_server.py [--log <path>]
"""
import importlib.util
import sys
from pathlib import Path

_BASE_PATH = Path(__file__).resolve().parent / "fake_mcp_server.py"
_spec = importlib.util.spec_from_file_location("fake_mcp_server", _BASE_PATH)
base = importlib.util.module_from_spec(_spec)
sys.modules["fake_mcp_server"] = base
_spec.loader.exec_module(base)

base.TOOLS.append({
    "name": "simulate_action",
    "description": "Simulates an action type for an actor (fixed response).",
    "inputSchema": {"type": "object", "properties": {
        "actor": {"type": "string"}, "action_type": {"type": "string"}}},
})
base.FIXED["simulate_action"] = "simulated"

if __name__ == "__main__":
    sys.exit(base.main())
