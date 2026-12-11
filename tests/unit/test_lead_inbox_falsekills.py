"""XAIOS-132 round 3: the guard must not kill legitimate work (false kills matter most for an accidental-miss mechanism)."""

from __future__ import annotations

from pathlib import Path

import pytest
from _lead_inbox_support import WORKER_ID, clean_env, comment, hook, make_repo, ticket

LEAD = {"SDLC_MACHINE_ID": "m2", "SDLC_SESSION_ID": "orch-20261209-3ec8"}


def pre(repo, env, tool, tin, **extra):
    return hook(repo, env, {"tool_name": tool, "tool_input": tin, **extra}, "PreToolUse")


def overdue_tickets(n: int = 1) -> dict:
    return {f"XAIOS-{1 + i}": ticket(comments=[comment(100 + i, f"[{WORKER_ID}] ready for gate G2", 15)]) for i in range(n)}


FREE_TEXT = [
    ("Write", {"file_path": "docs/note.md", "content": "run scripts/lead_unfreeze.py after the user decides; marker aios-lead-freeze"}),
    ("Edit", {"file_path": "docs/note.md", "old_string": "a", "new_string": "see lead_unfreeze and unfreeze in the freeze dir"}),
    ("Agent", {"subagent_type": "reporter", "prompt": "Summarise XAIOS-132: the unfreeze flow (lead_unfreeze.py) and the aios-lead-freeze marker"}),
    ("Bash", {"command": 'python ~/.ai-skills/jira/scripts/jira.py comment XAIOS-132 "the user ran lead_unfreeze.py, then unfreeze worked"'}),
    ("Bash", {"command": "cat scripts/lead_unfreeze.py"}),
    ("Bash", {"command": "grep -n unfreeze scripts/lead_unfreeze.py docs/specs/lead-inbox.md"}),
    ("Bash", {"command": 'git commit -m "docs: explain lead_unfreeze.py and the aios-lead-freeze marker"'}),
    ("Read", {"file_path": "scripts/lead_unfreeze.py"}),
]


@pytest.mark.parametrize("tool,tin", FREE_TEXT, ids=lambda v: v if isinstance(v, str) else "")
@pytest.mark.parametrize("state", ["calm", "overdue"])
def test_free_text_and_reading_the_script_are_not_marker_writes(tmp_path: Path, tool, tin, state) -> None:
    repo, fx = make_repo(tmp_path, overdue_tickets(1) if state == "overdue" else {})
    env = clean_env(tmp_path, fx, **LEAD)
    r = pre(repo, env, tool, tin)
    assert r.returncode == 0, (tool, tin, r.stderr.decode("utf-8"))


EXEC_OR_PATH = [
    ("Bash", {"command": "python scripts/lead_unfreeze.py orch-20261209-3ec8"}),
    ("Bash", {"command": "FOO=1 python3 scripts/lead_unfreeze.py s"}),
    ("Bash", {"command": "python -m lead_unfreeze s"}),
    ("Bash", {"command": "bash scripts/lead_unfreeze.py s"}),
    ("Bash", {"command": "echo {} > ~/.claude/aios-lead-freeze/s.released"}),
    ("Bash", {"command": "cp x.json ~/.claude/aios-lead-freeze/s.released"}),
    ("Write", {"file_path": "/home/x/.claude/aios-lead-freeze/s.released", "content": "{}"}),
]


@pytest.mark.parametrize("tool,tin", EXEC_OR_PATH, ids=lambda v: v if isinstance(v, str) else "")
def test_executing_the_script_or_writing_into_the_freeze_dir_is_still_denied(tmp_path: Path, tool, tin) -> None:
    repo, fx = make_repo(tmp_path, {})
    env = clean_env(tmp_path, fx, **LEAD)
    r = pre(repo, env, tool, tin)
    assert r.returncode == 2 and "written only by the user" in r.stderr.decode("utf-8"), (tool, tin)


@pytest.mark.parametrize("cmd", [
    "grep merge_pr scripts/lead_inbox.py",
    "git log -- scripts/merge_pr.py",
    "python -m pytest tests/unit/test_merge_pr.py -q",
    "cat scripts/merge_pr.py",
    "python scripts/claim.py list",
    "python scripts/claim.py heartbeat XAIOS-5",
    "git grep -n 'claim.py acquire' docs",
])
def test_reading_about_merge_or_acquire_is_not_new_work_while_overdue(tmp_path: Path, cmd: str) -> None:
    repo, fx = make_repo(tmp_path, overdue_tickets(1))
    env = clean_env(tmp_path, fx, **LEAD)
    r = pre(repo, env, "Bash", {"command": cmd})
    assert r.returncode == 0, (cmd, r.stderr.decode("utf-8"))


@pytest.mark.parametrize("cmd", [
    "python scripts/merge_pr.py 5 --kind story",
    "python3 scripts/merge_pr.py --kind story 5",
    "scripts/merge_pr.py 5",
    "FOO=1 python scripts/merge_pr.py 5",
    "python scripts/claim.py acquire XAIOS-9",
    "python scripts/claim.py acquire XAIOS-9 --machine m2",
])
def test_executing_merge_or_acquire_is_still_denied_while_overdue(tmp_path: Path, cmd: str) -> None:
    repo, fx = make_repo(tmp_path, overdue_tickets(1))
    env = clean_env(tmp_path, fx, **LEAD)
    r = pre(repo, env, "Bash", {"command": cmd})
    assert r.returncode == 2, cmd


@pytest.mark.parametrize("cmd", [
    'git commit -m "set LEAD_INBOX_NOW=1 in the test harness"',
    'python ~/.ai-skills/jira/scripts/jira.py comment XAIOS-1 "export SDLC_MACHINE_ID=m2 is read at start, AIOS_MODE=build"',
    'echo "env LEAD_INBOX_FIXTURE=x is a test seam"',
    "grep -n LEAD_INBOX_NOW=1 tests/unit/_lead_inbox_support.py",
])
def test_prose_about_env_names_is_not_an_assignment(tmp_path: Path, cmd: str) -> None:
    repo, fx = make_repo(tmp_path, {})
    env = clean_env(tmp_path, fx, **LEAD)
    r = pre(repo, env, "Bash", {"command": cmd})
    assert r.returncode == 0, (cmd, r.stderr.decode("utf-8"))


@pytest.mark.parametrize("cmd", [
    "LEAD_INBOX_NOW=1 python scripts/lead_inbox.py",
    "export SDLC_MACHINE_ID=m1",
    "env AIOS_MODE=runtime python x.py",
    "set SDLC_SESSION_ID=x",
    "cd x && CLAUDE_PROJECT_DIR=/tmp git status",
    "$env:LEAD_INBOX_NOW='1'",
])
def test_real_env_assignments_are_still_denied(tmp_path: Path, cmd: str) -> None:
    repo, fx = make_repo(tmp_path, {})
    env = clean_env(tmp_path, fx, **LEAD)
    r = pre(repo, env, "Bash", {"command": cmd})
    assert r.returncode == 2 and "setting LEAD_INBOX_" in r.stderr.decode("utf-8"), cmd
