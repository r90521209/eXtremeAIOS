"""XAIOS-132: shell-running tools other than Bash (PowerShell, Monitor, any tool with a `command` field)."""

from __future__ import annotations

from pathlib import Path

import pytest
from _lead_inbox_support import WORKER_ID, clean_env, comment, hook, make_repo, ticket

LEAD = {"SDLC_MACHINE_ID": "m2", "SDLC_SESSION_ID": "orch-20261209-3ec8"}


def tickets(n: int) -> dict:
    return {f"XAIOS-{1 + i}": ticket(comments=[comment(100 + i, f"[{WORKER_ID}] ready for gate G2", 15)]) for i in range(n)}


def call(repo, env, tool, cmd, **extra):
    return hook(repo, env, {"tool_name": tool, "tool_input": {"command": cmd}, **extra}, "PreToolUse")


@pytest.mark.parametrize("tool", ["PowerShell", "Monitor", "SomeOtherShell"])
@pytest.mark.parametrize("n,state", [(1, "overdue"), (3, "frozen")])
def test_other_shell_tools_denied_while_overdue_or_frozen(tmp_path: Path, tool: str, n: int, state: str) -> None:
    repo, fx = make_repo(tmp_path, tickets(n))
    env = clean_env(tmp_path, fx, **LEAD)
    for extra in ({}, {"agent_id": "a", "agent_type": "general-purpose"}):
        r = call(repo, env, tool, "Get-ChildItem", **extra)
        assert r.returncode == 2 and "use Bash while items are overdue/frozen" in r.stderr.decode("utf-8"), (tool, state, extra)


@pytest.mark.parametrize("tool", ["PowerShell", "Monitor"])
def test_calm_other_shell_tools_pass_but_records_stay_protected(tmp_path: Path, tool: str) -> None:
    repo, fx = make_repo(tmp_path, {})
    env = clean_env(tmp_path, fx, **LEAD)
    assert call(repo, env, tool, "Get-ChildItem").returncode == 0
    for cmd in ("Remove-Item metrics/events/x", "Set-Content .tmp/lead_inbox/state.json x", "Remove-Item ~/.claude/aios-lead-freeze/S.released",
                "$env:LEAD_INBOX_NOW='1'; Get-Date", "Set-Content scripts/claim.py x"):
        assert call(repo, env, tool, cmd).returncode == 2, (tool, cmd)
