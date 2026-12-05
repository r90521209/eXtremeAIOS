#!/usr/bin/env python3
"""PostToolUse trace hook for X3 AIOS.

Spools one `tool_call` record for every AIOS MCP tool call (and every Agent delegation),
independent of what the agent chooses to report (runtime and assurance mode only; in
build mode nothing is spooled). Stores hashes and a short preview, not
full payloads: the gateway and tracker keep the authoritative content.

Never blocks. Any failure here is swallowed so that tracing cannot break a run; the
evidence completeness check will surface a missing trace.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import aios_hooklib as lib  # noqa: E402


def main() -> None:
    try:
        hook_input = json.load(sys.stdin)
        tool = hook_input.get("tool_name", "")
        server, mcp_tool = lib.parse_mcp(tool)
        if not (server in lib.AIOS_SERVERS or tool in ("Agent", "Task")):
            return
        tool_input = hook_input.get("tool_input") or {}
        response = hook_input.get("tool_response", hook_input.get("tool_result"))
        data = {
            "tool_name": tool,
            "tool_use_id": hook_input.get("tool_use_id"),
            "input_hash": lib.digest(tool_input),
            "response_hash": lib.digest(response),
            "keys": {
                k: tool_input.get(k)
                for k in ("case_id", "item_id", "step_item_id", "action_id", "action_type", "to_status", "doc_type", "doc_id", "subagent_type")
                if k in tool_input
            },
        }
        lib.spool("tool_call", hook_input, f"{tool}", data)
    except Exception:
        pass


if __name__ == "__main__":
    main()
    sys.exit(0)
