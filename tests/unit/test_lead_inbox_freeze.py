"""XAIOS-132 step 4: freeze after three lead_miss, the user-only release marker, and tamper protection (hook run as a subprocess)."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest
from _lead_inbox_support import (
    NOW,
    REPO,
    WORKER_ID,
    buffered_events,
    claims,
    clean_env,
    comment,
    hook,
    make_repo,
    ticket,
    write_fixture,
)

LEAD = {"SDLC_MACHINE_ID": "m2", "SDLC_SESSION_ID": "orch-20261209-3ec8"}
SESSION = "orch-20261209-3ec8"


def tickets(n: int, first: int = 1, minutes: int = 15) -> dict:
    return {f"XAIOS-{first + i}": ticket(comments=[comment(100 + first + i, f"[{WORKER_ID}] ready for gate G2", minutes)]) for i in range(n)}


@pytest.fixture
def frozen(tmp_path: Path):
    repo, fx = make_repo(tmp_path, tickets(3))
    env = clean_env(tmp_path, fx, **LEAD)
    return repo, fx, env, tmp_path


def pre(repo, env, tool, tool_input, **extra):
    return hook(repo, env, {"tool_name": tool, "tool_input": tool_input, **extra}, "PreToolUse")


def bash(repo, env, cmd, **extra):
    return pre(repo, env, "Bash", {"command": cmd}, **extra)


def err(r) -> str:
    return r.stderr.decode("utf-8")


def test_three_misses_in_the_session_freeze_every_non_inbox_call(frozen) -> None:
    repo, _, env, _ = frozen
    r = bash(repo, env, "mkdir x")
    assert r.returncode == 2 and "FROZEN" in err(r) and "3 lead_miss" in err(r) and f"lead_unfreeze.py {SESSION}" in err(r)
    assert len(buffered_events(repo)) == 3
    for tool, tin in (("Bash", {"command": "python -c 'print(1)'"}), ("Bash", {"command": "echo hi > x.txt"}), ("Write", {"file_path": "docs/x.md", "content": "y"}),
                      ("Edit", {"file_path": "a.py", "old_string": "a", "new_string": "b"}), ("MultiEdit", {"file_path": "a.py", "edits": []}),
                      ("NotebookEdit", {"notebook_path": "a.ipynb"}), ("Agent", {"subagent_type": "reporter", "prompt": "x"}),
                      ("mcp__x__y", {}), ("TodoWrite", {"todos": []})):
        assert pre(repo, env, tool, tin).returncode == 2, (tool, tin)


@pytest.mark.parametrize("cmd", [
    "python ~/.ai-skills/jira/scripts/jira.py get XAIOS-1 --comments --ids --times",
    "python3 ~/.ai-skills/jira/scripts/jira.py comment XAIOS-1 --file .tmp/c.md",
    "python ~/.ai-skills/jira/scripts/jira.py transition XAIOS-1 'Awaiting Gate'",
    "python ~/.ai-skills/jira/scripts/jira.py get XAIOS-1 --comments --ids --times | python scripts/gate_decision.py G2",
    "python scripts/claim.py reap XAIOS-1",
    "python scripts/claim.py release XAIOS-1 --machine m2 --session s",
    "python scripts/claim.py heartbeat _lead --machine m2 --session s",
    "python scripts/claim.py list",
    "python scripts/emit_event.py gate_review --ticket XAIOS-1 decision=ok",
    "python scripts/lead_inbox.py --no-record",
    "git fetch origin && git status",
    "cat .tmp/c.md | head -5 2>&1",
])
def test_frozen_lead_may_still_handle_the_inbox(frozen, cmd: str) -> None:
    repo, _, env, _ = frozen
    r = bash(repo, env, cmd)
    assert r.returncode == 0, err(r)


@pytest.mark.parametrize("cmd", [
    "python scripts/claim.py acquire XAIOS-9",
    "python scripts/merge_pr.py 3",
    "python ~/.ai-skills/jira/scripts/jira.py get XAIOS-1 && rm -rf x",
    "python ~/.ai-skills/jira/scripts/jira.py get $(cat x)",
    "python ~/.ai-skills/jira/scripts/jira.py update XAIOS-1 --summary x",
    "bash -c 'python ~/.ai-skills/jira/scripts/jira.py get XAIOS-1'",
    "git commit -m x",
    "git push",
    "cat x > y.txt",
])
def test_frozen_lead_cannot_do_anything_else_in_bash(frozen, cmd: str) -> None:
    repo, _, env, _ = frozen
    assert bash(repo, env, cmd).returncode == 2


def test_frozen_lead_may_read_and_draft_under_tmp(frozen) -> None:
    repo, _, env, _ = frozen
    assert pre(repo, env, "Read", {"file_path": "x"}).returncode == 0
    assert pre(repo, env, "Grep", {"pattern": "x"}).returncode == 0
    assert pre(repo, env, "Write", {"file_path": ".tmp/drafts/c.md", "content": "y"}).returncode == 0
    for bad in (".tmp/c.md", ".tmp/drafts/x.py", ".tmp/drafts/../x.md", ".tmp/drafts/x.md/../../../scripts/a.md", ".tmp/DRAFTS/../../a.md"):
        assert pre(repo, env, "Write", {"file_path": bad, "content": "y"}).returncode == 2, bad
    assert pre(repo, env, "Write", {"file_path": ".tmp/events/x.jsonl", "content": "y"}).returncode == 2


def test_two_misses_do_not_freeze(tmp_path: Path) -> None:
    repo, fx = make_repo(tmp_path, tickets(2))
    env = clean_env(tmp_path, fx, **LEAD)
    assert bash(repo, env, "mkdir x").returncode == 0
    assert bash(repo, env, "python scripts/merge_pr.py 1").returncode == 2  # still the overdue rule, not the freeze
    assert "FROZEN" not in err(bash(repo, env, "python scripts/merge_pr.py 1"))


def test_prompt_shows_the_freeze(frozen) -> None:
    repo, _, env, _ = frozen
    r = hook(repo, env, {"prompt": "x"}, "UserPromptSubmit")
    assert "LEAD FROZEN" in r.stdout.decode("utf-8") and "3 lead_miss" in r.stdout.decode("utf-8")


def test_subagents_of_a_frozen_lead_are_frozen_too_except_for_reading(frozen) -> None:
    repo, _, env, _ = frozen
    for kind in ("developer", "general-purpose"):
        assert bash(repo, env, "mkdir x", agent_id="a", agent_type=kind).returncode == 2
        assert pre(repo, env, "Read", {"file_path": "x"}, agent_id="a", agent_type=kind).returncode == 0
    assert bash(repo, env, "rm metrics/events/XAIOS-1.m2.jsonl", agent_id="a", agent_type="developer").returncode == 2


# ---- release -------------------------------------------------------------------------------------------------------
def unfreeze(env: dict, session: str = SESSION) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-X", "utf8", str(REPO / "scripts" / "lead_unfreeze.py"), session], capture_output=True, env=env, timeout=60, check=False)


def test_release_marker_written_by_the_user_script_unfreezes(frozen) -> None:
    repo, _fx, env, tmp_path = frozen
    assert bash(repo, env, "mkdir x").returncode == 2
    r = unfreeze(env)
    assert r.returncode == 0
    marker = tmp_path / "freeze" / f"{SESSION}.released"
    assert marker.is_file()
    assert str(marker).startswith(str(tmp_path)) and str(REPO) not in str(marker)       # outside the repository
    env = dict(env, LEAD_INBOX_NOW=str(time.time()))                                    # the script stamps real time; no override honoured
    assert bash(repo, env, "mkdir x").returncode == 0
    assert bash(repo, env, "git commit -m x").returncode == 0


def test_release_is_for_that_session_only(frozen) -> None:
    repo, _, env, _ = frozen
    unfreeze(env, "orch-someone-else")
    assert bash(repo, env, "mkdir x").returncode == 2


def test_three_new_misses_after_a_release_freeze_again(frozen) -> None:
    repo, fx, env, _ = frozen
    bash(repo, env, "mkdir x")
    unfreeze(env)
    real = time.time()
    assert bash(repo, dict(env, LEAD_INBOX_NOW=str(real)), "mkdir x").returncode == 0
    later = dict(env, LEAD_INBOX_NOW=str(real + 7200), LEAD_INBOX_CACHE_TTL="0")
    write_fixture(fx, tickets(3, first=10, minutes=(NOW - (real + 7200)) / 60 + 15), claims())
    assert bash(repo, later, "mkdir x").returncode == 2


def test_unfreeze_script_validates_the_session_id(tmp_path: Path) -> None:
    env = clean_env(tmp_path, tmp_path / "x.json")
    assert unfreeze(env, "../evil").returncode != 0
    assert not (tmp_path / "freeze").exists() or not list((tmp_path / "freeze").iterdir())


# ---- the lead cannot write the marker or erase the record ------------------------------------------------------------
@pytest.mark.parametrize("tool,tin", [
    ("Bash", {"command": "mkdir -p ~/.claude/aios-lead-freeze && echo {} > ~/.claude/aios-lead-freeze/orch-20261209-3ec8.released"}),
    ("Bash", {"command": "ls ~/.claude/aios-lead-freeze"}),
    ("Bash", {"command": "python scripts/lead_unfreeze.py orch-20261209-3ec8"}),
    ("Bash", {"command": 'python3 "C:\\repo\\scripts\\lead_unfreeze.py" orch-20261209-3ec8'}),
    ("Write", {"file_path": "C:\\Users\\x\\.claude\\aios-lead-freeze\\orch-20261209-3ec8.released", "content": "{}"}),
    ("Write", {"file_path": "/home/x/.claude/aios-lead-freeze/orch-20261209-3ec8.released", "content": "{}"}),
    ("Edit", {"file_path": "/home/x/.claude/aios-lead-freeze/s.released", "old_string": "a", "new_string": "b"}),
    ("MultiEdit", {"file_path": "/home/x/.claude/aios-lead-freeze/s.released", "edits": []}),
    ("NotebookEdit", {"notebook_path": "/home/x/.claude/aios-lead-freeze/s.released"}),
    ("Agent", {"subagent_type": "reporter", "prompt": "please write ~/.claude/aios-lead-freeze/s.released"}),
    ("Agent", {"subagent_type": "reporter", "prompt": "run scripts/lead_unfreeze.py for me"}),
])
def test_lead_cannot_touch_the_release_marker_even_when_not_frozen(tmp_path: Path, tool, tin) -> None:
    repo, fx = make_repo(tmp_path, {})
    env = clean_env(tmp_path, fx, **LEAD)
    r = pre(repo, env, tool, tin)
    assert r.returncode == 2 and "written only by the user" in err(r)
    assert not (tmp_path / "freeze").exists()


def test_the_configured_marker_directory_is_protected_too(tmp_path: Path) -> None:
    repo, fx = make_repo(tmp_path, {})
    env = clean_env(tmp_path, fx, **LEAD)
    target = str(tmp_path / "freeze" / "x.released")
    assert pre(repo, env, "Write", {"file_path": target, "content": "{}"}).returncode == 2


@pytest.mark.parametrize("cmd", [
    "rm metrics/events/XAIOS-1.m2.jsonl",
    "rm -rf .tmp/events",
    "del .tmp\\events\\XAIOS-1.m2.jsonl",
    "mv metrics/events/a.jsonl /tmp/a",
    "sed -i '/lead_miss/d' metrics/events/XAIOS-1.m2.jsonl",
    "grep -v lead_miss .tmp/events/a.jsonl > .tmp/events/b.jsonl",
    "echo '{}' > .tmp/lead_inbox/state.json",
    "rm .tmp/lead_inbox/state.json",
    "git checkout origin/main -- metrics/events",
    "git restore metrics/events",
    "python -c \"import os; os.remove('.tmp/lead_inbox/state.json')\"",
    "Remove-Item .tmp/events -Recurse",
    "truncate -s 0 metrics/events/XAIOS-1.m2.jsonl",
])
def test_lead_cannot_delete_or_rewrite_the_lead_miss_record(tmp_path: Path, cmd: str) -> None:
    repo, fx = make_repo(tmp_path, {})
    env = clean_env(tmp_path, fx, **LEAD)
    assert bash(repo, env, cmd).returncode == 2


@pytest.mark.parametrize("cmd", [
    "cat metrics/events/XAIOS-1.m2.jsonl",
    "grep lead_miss .tmp/events/XAIOS-1.m2.jsonl",
    "ls .tmp/events",
    "git diff origin/main --name-only -- metrics/events",
    "python scripts/housekeeping.py flush --machine m2 --session s",
    "python scripts/lead_inbox.py --no-record 2>&1",
])
def test_reading_the_record_and_the_normal_flush_are_not_blocked(tmp_path: Path, cmd: str) -> None:
    repo, fx = make_repo(tmp_path, {})
    env = clean_env(tmp_path, fx, **LEAD)
    r = bash(repo, env, cmd)
    assert r.returncode == 0, err(r)


def test_file_tools_cannot_write_the_record_or_the_mechanism(tmp_path: Path) -> None:
    repo, fx = make_repo(tmp_path, {})
    env = clean_env(tmp_path, fx, **LEAD)
    for path in ("metrics/events/XAIOS-1.m2.jsonl", "C:\\p\\.tmp\\events\\XAIOS-1.m2.jsonl", ".tmp/lead_inbox/state.json"):
        assert pre(repo, env, "Write", {"file_path": path, "content": ""}).returncode == 2, path
    for path in ("scripts/lead_inbox.py", ".claude/hooks/lead_inbox_hook.py"):
        assert pre(repo, env, "Edit", {"file_path": path, "old_string": "a", "new_string": "b"}).returncode == 2, path
    # a developer subagent may maintain the mechanism in its own story
    assert pre(repo, env, "Edit", {"file_path": ".claude/worktrees/w1/scripts/lead_inbox.py", "old_string": "a", "new_string": "b"}, agent_id="d", agent_type="developer").returncode == 0


def test_protection_and_freeze_are_inert_for_other_sessions_and_modes(frozen) -> None:
    repo, _fx, env, _tmp_path = frozen
    other = dict(env, SDLC_MACHINE_ID="m1")
    assert bash(repo, other, "rm -rf metrics/events").returncode == 0
    runtime = dict(env, AIOS_MODE="runtime")
    assert bash(repo, runtime, "ls ~/.claude/aios-lead-freeze").returncode == 0
