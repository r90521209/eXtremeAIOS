"""XAIOS-132: the jira allow set is the jira-skill script only; the mechanism files cannot be edited in the main checkout."""

from __future__ import annotations

from pathlib import Path

import pytest
from _lead_inbox_support import WORKER_ID, clean_env, comment, hook, make_repo, ticket

LEAD = {"SDLC_MACHINE_ID": "m2", "SDLC_SESSION_ID": "orch-20261209-3ec8"}


def tickets(n: int) -> dict:
    return {f"XAIOS-{1 + i}": ticket(comments=[comment(100 + i, f"[{WORKER_ID}] ready for gate G2", 15)]) for i in range(n)}


def bash(repo, env, cmd):
    return hook(repo, env, {"tool_name": "Bash", "tool_input": {"command": cmd}}, "PreToolUse")


@pytest.fixture
def frozen(tmp_path: Path):
    repo, fx = make_repo(tmp_path, tickets(3))
    env = clean_env(tmp_path, fx, **LEAD)
    assert bash(repo, env, "echo x").returncode == 0                       # records the three misses
    return repo, env


def test_frozen_repo_jira_script_is_denied_even_if_the_file_exists(frozen) -> None:
    repo, env = frozen
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "jira.py").write_text("print(1)\n", encoding="utf-8")
    prod = {k: v for k, v in env.items() if not k.startswith("LEAD_INBOX_TEST_")}           # a real lead session has no test override
    for cmd in ("python scripts/jira.py get XAIOS-1", "python3 ./scripts/jira.py comment XAIOS-1 --file .tmp/drafts/c.md"):
        assert bash(repo, prod, cmd).returncode == 2, cmd
    assert bash(repo, prod, "python ~/.ai-skills/jira/scripts/jira.py get XAIOS-1").returncode == 0


def test_test_override_is_ignored_outside_the_temp_dir_or_without_the_marker(frozen) -> None:
    repo, env = frozen
    no_marker = {k: v for k, v in env.items() if k != "LEAD_INBOX_TEST_RUN"}
    assert bash(repo, no_marker, "python scripts/jira.py get XAIOS-1").returncode == 2
    elsewhere = dict(env, LEAD_INBOX_TEST_JIRA=str(Path(__file__).resolve().parents[2] / "scripts" / "jira.py"))
    assert bash(repo, elsewhere, "python scripts/jira.py get XAIOS-1").returncode == 2
    assert bash(repo, env, "python scripts/jira.py get XAIOS-1").returncode == 0           # the override under the temp dir works in a test run


@pytest.mark.parametrize("rel", ["scripts/claim.py", "scripts/emit_event.py", "scripts/gate_decision.py", "scripts/lead_inbox.py", "scripts/jira.py",
                                 "scripts/lead_unfreeze.py", ".claude/hooks/lead_inbox_hook.py", ".claude/hooks/lead_inbox_shell.py"])
@pytest.mark.parametrize("state", ["clean", "overdue", "frozen"])
def test_mechanism_files_cannot_be_edited_in_the_main_checkout(tmp_path: Path, rel: str, state: str) -> None:
    repo, fx = make_repo(tmp_path, tickets({"clean": 0, "overdue": 1, "frozen": 3}[state]))
    env = clean_env(tmp_path, fx, **LEAD)
    assert bash(repo, env, "echo x").returncode == 0
    for tool in ("Write", "Edit", "MultiEdit"):
        payload = {"tool_name": tool, "tool_input": {"file_path": rel, "content": "x", "old_string": "a", "new_string": "b"}}
        assert hook(repo, env, payload, "PreToolUse").returncode == 2, (tool, rel, state)
        sub = dict(payload, agent_id="a1", agent_type="developer")                          # a subagent too, at the main-checkout path
        assert hook(repo, env, sub, "PreToolUse").returncode == 2, (tool, rel, state)
    assert bash(repo, env, f"sed -i s/a/b/ {rel}").returncode == 2


def test_subagent_may_edit_a_worktree_copy_of_the_mechanism(tmp_path: Path) -> None:
    repo, fx = make_repo(tmp_path, {})
    env = clean_env(tmp_path, fx, **LEAD)
    payload = {"tool_name": "Edit", "tool_input": {"file_path": ".claude/worktrees/w1/scripts/claim.py", "old_string": "a", "new_string": "b"},
               "agent_id": "a1", "agent_type": "developer"}
    assert hook(repo, env, payload, "PreToolUse").returncode == 0
