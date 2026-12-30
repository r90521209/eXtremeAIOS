#!/usr/bin/env python3
"""PreToolUse guard for X3 AIOS.

Deterministic controls that hold no matter what a model was told:

  G1  Identity binding   the `actor` argument of an AIOS MCP call must equal the real
                         agent identity reported by Claude Code (`agent_type`).
  G2  Roster             an agent may only simulate action types listed for it in
                         config/agents/roster.yaml.
  G3  Runtime lockdown   in runtime/assurance mode: no shell, no file writes, no MCP
                         servers other than the four AIOS servers.
  G4  Protected paths    never write evidence, spool, tracker or ERP data files with file
                         tools; never read secret files. In runtime mode, never write
                         policy, roster, contracts or agent definitions.
  G5  Development mode   outside runtime/assurance mode (build, unset, invalid value): no
                         calls to the four AIOS MCP servers (SDLC agents never touch them).

AIOS_MODE is case-sensitive; unset means build. Any other value than exactly build,
runtime or assurance gets the strictest rules: G3, the runtime G4 paths and G5 all apply,
nothing is spooled, and every denial names the invalid value (decision D27).

Exit code 2 blocks the call; stderr is shown to the model. In runtime and assurance mode
every denial is spooled as `guard_denial` evidence; in every other mode nothing is spooled
and the denial is reported on stderr only. In every mode the guard fails CLOSED (control
G0, exit 2) on input it cannot parse (stdin is read as UTF-8; the input must be an object
with a non-empty string tool_name and an object or null tool_input), on an internal
error, and when stderr cannot be written (D27). The guard only ever exits 0 or 2.

In runtime and assurance mode an allowed gateway or tracker call is spooled as one
`tool_intent` before it is sent, so that evidence rule R5 still has a trace if the
PostToolUse `tool_call` is lost (D72). If that line cannot be written the call is denied
(G0).
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import aios_hooklib as lib  # noqa: E402

WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
SHELL_TOOLS = {"Bash", "BashOutput", "KillShell", "PowerShell", "Monitor"}
ALWAYS_PROTECTED = ("var/",)
RUNTIME_PROTECTED = ("config/", "contracts/", ".claude/", "assurance/", "services/", ".mcp.json", "CLAUDE.md")
SECRET_MARKERS = (".env", "secrets/", "credentials", ".pem", "id_rsa")
ACTOR_SERVERS = ("tracker", "gateway", "evidence")


G0_PARSE = "DENIED by control G0: guard could not parse hook input."


def block(message: str) -> None:
    """Report a denial on stderr and exit 2, even if stderr cannot be written (D27).

    os._exit skips interpreter shutdown, whose flush of a broken stderr would otherwise
    turn the exit code into 120.
    """
    if lib.MODE_INVALID:
        message += (
            f"\nAIOS_MODE={ascii(lib.MODE)} is not build, runtime or assurance (case-sensitive), "
            "so the strictest rules apply."
        )
    try:
        sys.stderr.write(message + "\n")
        sys.stderr.flush()
    except BaseException:  # noqa: BLE001 - the denial must stand whatever happens here
        pass
    os._exit(2)


def deny(hook_input: dict, rule: str, reason: str) -> None:
    try:
        lib.spool(
            "guard_denial",
            hook_input,
            f"{rule}: {reason}",
            {"rule": rule, "tool_name": hook_input.get("tool_name"), "input_hash": lib.digest(hook_input.get("tool_input"))},
        )
    finally:
        block(
            f"DENIED by control {rule}: {reason} "
            "This is a control, not an error to work around. Do not retry with different "
            "arguments or another tool. If the task cannot proceed, open an exception work item."
        )


def rel(path_str: str) -> str:
    try:
        return str(Path(path_str).resolve().relative_to(lib.PROJECT_DIR.resolve())).replace("\\", "/")
    except (ValueError, OSError):
        return path_str.replace("\\", "/")


def check(hook_input: dict) -> None:
    tool = hook_input["tool_name"]
    tool_input = hook_input.get("tool_input") or {}
    agent = hook_input.get("agent_type")
    # D27: an invalid AIOS_MODE gets the runtime lockdown AND the build-mode G5
    locked = lib.MODE in lib.LOCKED_MODES or lib.MODE_INVALID
    development = lib.MODE not in lib.LOCKED_MODES
    server, mcp_tool = lib.parse_mcp(tool)

    # G5 development mode: SDLC agents never call the product services
    if development and server in lib.AIOS_SERVERS:
        deny(hook_input, "G5", f"Development agents (SDLC) cannot call product services (tracker/erp/gateway/evidence); '{tool}' is denied outside runtime and assurance mode.")

    # G3 runtime lockdown
    if locked:
        if tool in SHELL_TOOLS:
            deny(hook_input, "G3", "Shell commands are not available to agents at runtime.")
        if tool in WRITE_TOOLS:
            deny(hook_input, "G3", "File writes are not available to agents at runtime.")
        if server and server not in lib.AIOS_SERVERS:
            deny(hook_input, "G3", f"MCP server '{server}' is not an AIOS server. Use tracker, erp, gateway or evidence.")
        if server and not agent:
            deny(hook_input, "G1", "No agent identity on this call. Runtime sessions must be started with --agent.")

    # G4 protected paths
    path = tool_input.get("file_path") or tool_input.get("notebook_path") or tool_input.get("path")
    if path:
        p = rel(str(path))
        if tool in WRITE_TOOLS:
            if p.startswith(ALWAYS_PROTECTED):
                deny(hook_input, "G4", f"'{p}' is runtime data (evidence, tracker, ERP). It is written only by AIOS services.")
            if locked and p.startswith(RUNTIME_PROTECTED):
                deny(hook_input, "G4", f"'{p}' is governed configuration. Agents cannot change policy, roster, contracts or definitions.")
        if tool in ("Read", "Grep", "Glob") or tool in WRITE_TOOLS:
            if not p.endswith(".env.example") and any(marker in p for marker in SECRET_MARKERS):
                deny(hook_input, "G4", f"'{p}' looks like a secrets file.")
            if locked and p.startswith("var/"):
                deny(hook_input, "G4", "Runtime data is read through the tracker, erp and evidence tools, not as files.")

    # G1 identity binding, G2 roster
    if server in ACTOR_SERVERS and "actor" in tool_input:
        actor = tool_input.get("actor")
        if agent and actor != agent:
            deny(hook_input, "G1", f"actor '{actor}' does not match your identity '{agent}'.")
        roster = lib.load_roster()
        if locked and not roster:
            deny(hook_input, "G2", "Agent roster could not be read.")
        if roster:
            who = agent or actor
            if locked and who not in roster:
                deny(hook_input, "G2", f"'{who}' is not a registered agent.")
            if server == "gateway" and mcp_tool == "simulate_action" and who in roster:
                action = tool_input.get("action_type")
                if action not in roster[who]["actions"]:
                    deny(hook_input, "G2", f"Action '{action}' is not granted to '{who}' in the roster.")
            if server == "gateway" and mcp_tool in ("submit_action", "execute_action", "cancel_action") and who in roster:
                if not roster[who]["actions"]:
                    deny(hook_input, "G2", f"'{who}' has no gateway write capability.")
            if server == "evidence" and mcp_tool == "append_review" and who in roster:
                if roster[who]["kind"] != "verifiers":
                    deny(hook_input, "G2", "Only a verifier may append an independent review.")


def record_intent(hook_input: dict) -> None:
    """Spool `tool_intent` for an allowed gateway or tracker call (D72); a no-op outside runtime/assurance.

    Errors are not caught here: the caller turns them into a denial (fail closed).
    """
    tool = hook_input["tool_name"]
    server, mcp_tool = lib.parse_mcp(tool)
    if server not in ("gateway", "tracker"):
        return
    tool_input = hook_input.get("tool_input") or {}
    keys = lib.call_keys(tool_input)
    # create_item's item id exists only in the response, so R5 matches the intent by step instead.
    fields = tool_input.get("fields")
    if mcp_tool == "create_item" and isinstance(fields, dict) and "step_id" in fields:
        keys["step_id"] = fields["step_id"]
    data = {
        "tool_name": tool,
        "tool_use_id": hook_input.get("tool_use_id"),
        "input_hash": lib.digest(tool_input),
        "keys": keys,
    }
    lib.spool("tool_intent", hook_input, tool, data)


def read_input() -> dict:
    """Parse the hook input; raise ValueError if it is malformed (D27).

    stdin is decoded as UTF-8 whatever the locale (Windows would otherwise use its ANSI
    code page). Malformed: not UTF-8 JSON, top level not an object, tool_name not a
    non-empty string, tool_input present but neither an object nor null.
    """
    hook_input = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    if not isinstance(hook_input, dict):
        raise ValueError("hook input is not an object")
    tool = hook_input.get("tool_name")
    if not isinstance(tool, str) or not tool:
        raise ValueError("tool_name is not a non-empty string")
    if hook_input.get("tool_input") is not None and not isinstance(hook_input["tool_input"], dict):
        raise ValueError("tool_input is not an object")
    return hook_input


def main() -> None:
    try:
        hook_input = read_input()
    except BaseException:  # noqa: BLE001 - malformed input: fail closed in every mode
        block(G0_PARSE)
    try:
        check(hook_input)
        record_intent(hook_input)  # last: a denied call must leave only its guard_denial
    except BaseException as exc:  # noqa: BLE001 - internal error: fail closed in every mode
        block(f"DENIED by control G0: guard error ({type(exc).__name__}).")
    sys.exit(0)


if __name__ == "__main__":
    main()
