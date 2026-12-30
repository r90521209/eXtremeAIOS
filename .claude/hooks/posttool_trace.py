#!/usr/bin/env python3
"""PostToolUse trace hook for X3 AIOS.

Spools one `tool_call` record for every AIOS MCP tool call (and every Agent delegation),
independent of what the agent chooses to report (runtime and assurance mode only; in
build mode nothing is spooled). Stores hashes and a short preview, not
full payloads: the gateway and tracker keep the authoritative content. From a
gateway or tracker response only the created ids are kept (`response_keys`, D67).

Never blocks. Any failure here is swallowed so that tracing cannot break a run; the
evidence completeness check will surface a missing trace.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import aios_hooklib as lib  # noqa: E402


MAX_ID_LENGTH = 128


def response_keys(server: str | None, response: object) -> dict[str, str]:
    """The ids a gateway or tracker response reports: top-level `action_id` and `item.id`.

    Accepts a list of content blocks (JSON in a text block), a JSON object (with or without
    `structuredContent`) or a JSON string. Anything unreadable yields {} so the call is still recorded.
    """
    if server not in ("gateway", "tracker"):
        return {}
    try:
        body = response
        if isinstance(body, list):
            body = next(block["text"] for block in body if block.get("type") == "text")
        if isinstance(body, str):
            body = json.loads(body)
        structured = body.get("structuredContent")
        if isinstance(structured, dict):
            body = structured
        item = body.get("item")
        found = {"action_id": body.get("action_id"), "item_id": item.get("id") if isinstance(item, dict) else None}
    except Exception:
        return {}
    # ASCII only: a lone surrogate would make the spool write fail and lose the whole record.
    return {k: v for k, v in found.items() if isinstance(v, str) and 0 < len(v) <= MAX_ID_LENGTH and v.isascii()}


def build_data(hook_input: dict) -> dict:
    """The `data` of the `tool_call` record for one hook input (also used by the scripted test agent)."""
    tool = hook_input.get("tool_name", "")
    server, _ = lib.parse_mcp(tool)
    tool_input = hook_input.get("tool_input") or {}
    response = hook_input.get("tool_response", hook_input.get("tool_result"))
    return {
        "tool_name": tool,
        "tool_use_id": hook_input.get("tool_use_id"),
        "input_hash": lib.digest(tool_input),
        "response_hash": lib.digest(response),
        "keys": {
            k: tool_input.get(k)
            for k in ("case_id", "item_id", "step_item_id", "action_id", "action_type", "to_status", "doc_type", "doc_id", "subagent_type")
            if k in tool_input
        },
        "response_keys": response_keys(server, response),
    }


def main() -> None:
    try:
        hook_input = json.load(sys.stdin)
        tool = hook_input.get("tool_name", "")
        server, _ = lib.parse_mcp(tool)
        if not (server in lib.AIOS_SERVERS or tool in ("Agent", "Task")):
            return
        lib.spool("tool_call", hook_input, f"{tool}", build_data(hook_input))
    except Exception:
        pass


if __name__ == "__main__":
    main()
    sys.exit(0)
