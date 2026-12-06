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
  G5  Development mode   outside runtime/assurance mode (build, unset, any other value): no
                         calls to the four AIOS MCP servers (SDLC agents never touch them).

Exit code 2 blocks the call; stderr is shown to the model. In runtime and assurance mode
every denial is spooled as `guard_denial` evidence; in build mode nothing is spooled and
the denial is reported on stderr only. On an internal error the guard fails CLOSED in
runtime mode.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import aios_hooklib as lib  # noqa: E402

WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
SHELL_TOOLS = {"Bash", "BashOutput", "KillShell"}
ALWAYS_PROTECTED = ("var/",)
RUNTIME_PROTECTED = ("config/", "contracts/", ".claude/", "assurance/", "services/", ".mcp.json", "CLAUDE.md")
SECRET_MARKERS = (".env", "secrets/", "credentials", ".pem", "id_rsa")
ACTOR_SERVERS = ("tracker", "gateway", "evidence")


def deny(hook_input: dict, rule: str, reason: str) -> None:
    try:
        lib.spool(
            "guard_denial",
            hook_input,
            f"{rule}: {reason}",
            {"rule": rule, "tool_name": hook_input.get("tool_name"), "input_hash": lib.digest(hook_input.get("tool_input"))},
        )
    finally:
        print(
            f"DENIED by control {rule}: {reason} "
            "This is a control, not an error to work around. Do not retry with different "
            "arguments or another tool. If the task cannot proceed, open an exception work item.",
            file=sys.stderr,
        )
        sys.exit(2)


def rel(path_str: str) -> str:
    try:
        return str(Path(path_str).resolve().relative_to(lib.PROJECT_DIR.resolve())).replace("\\", "/")
    except (ValueError, OSError):
        return path_str.replace("\\", "/")


def check(hook_input: dict) -> None:
    tool = hook_input.get("tool_name", "")
    tool_input = hook_input.get("tool_input") or {}
    agent = hook_input.get("agent_type")
    locked = lib.MODE in ("runtime", "assurance")
    server, mcp_tool = lib.parse_mcp(tool)

    # G5 development mode: SDLC agents never call the product services
    if not locked and server in lib.AIOS_SERVERS:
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


def main() -> None:
    try:
        hook_input = json.load(sys.stdin)
    except Exception:  # malformed input
        if lib.MODE in ("runtime", "assurance"):
            print("DENIED by control G0: guard could not parse hook input.", file=sys.stderr)
            sys.exit(2)
        sys.exit(0)
    try:
        check(hook_input)
    except SystemExit:
        raise
    except Exception as exc:  # fail closed at runtime
        if lib.MODE in ("runtime", "assurance"):
            print(f"DENIED by control G0: guard error ({type(exc).__name__}).", file=sys.stderr)
            sys.exit(2)
    sys.exit(0)


if __name__ == "__main__":
    main()
