"""XAIOS-132 step 3: the lead inbox hook (UserPromptSubmit / PreToolUse / Stop), run as a subprocess with JSON on stdin."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _lead_inbox_support import (
    AI_M2,
    LEAD_ID,
    WORKER_ID,
    claims,
    clean_env,
    comment,
    hook,
    make_repo,
    ticket,
    write_fixture,
)

READY = f"[{WORKER_ID}] ready for gate G2 (PR 7)"
REPORT = f"[GATE REPORT G2] XAIOS-1\n[{LEAD_ID}] report"
LEAD = {"SDLC_MACHINE_ID": "m2", "SDLC_SESSION_ID": "orch-20261209-3ec8"}
OVERDUE = {"XAIOS-1": ticket(comments=[comment(10, READY, 15)])}
CLEAN = {"XAIOS-1": ticket()}


@pytest.fixture
def lead(tmp_path: Path):
    repo, fx = make_repo(tmp_path, OVERDUE)
    return repo, fx, clean_env(tmp_path, fx, **LEAD)


def pre(repo, env, tool, tool_input, **extra):
    return hook(repo, env, {"tool_name": tool, "tool_input": tool_input, **extra}, "PreToolUse")


def bash(repo, env, cmd, **extra):
    return pre(repo, env, "Bash", {"command": cmd}, **extra)


def err(r) -> str:
    return r.stderr.decode("utf-8")


def out(r) -> str:
    return r.stdout.decode("utf-8")


# ---- UserPromptSubmit: injection ---------------------------------------------------------------------------------
def test_prompt_injects_items_and_oldest_age(lead) -> None:
    repo, _, env = lead
    r = hook(repo, env, {"prompt": "loop"}, "UserPromptSubmit")
    assert r.returncode == 0
    assert "LEAD INBOX: 1 items, oldest 15 min" in out(r) and "XAIOS-1 ready_for_gate" in out(r) and "OVERDUE" in out(r)


def test_prompt_clean(tmp_path: Path) -> None:
    repo, fx = make_repo(tmp_path, CLEAN)
    r = hook(repo, clean_env(tmp_path, fx, **LEAD), {"prompt": "x"}, "UserPromptSubmit")
    assert r.returncode == 0 and out(r).strip() == "LEAD INBOX: clean"


def test_prompt_check_failed_is_visible_and_not_clean(tmp_path: Path) -> None:
    repo, fx = make_repo(tmp_path, CLEAN)
    write_fixture(fx, CLEAN, claims(), fail_jira=True)
    r = hook(repo, clean_env(tmp_path, fx, **LEAD), {"prompt": "x"}, "UserPromptSubmit")
    assert r.returncode == 0 and "LEAD INBOX: CHECK FAILED (" in out(r) and "clean" not in out(r)
    assert (repo / ".tmp" / "lead_inbox" / "check_failed.log").is_file()  # recorded


def test_prompt_unset_machine_says_inactive(tmp_path: Path) -> None:
    repo, fx = make_repo(tmp_path, OVERDUE)
    r = hook(repo, clean_env(tmp_path, fx), {"prompt": "x"}, "UserPromptSubmit")
    assert r.returncode == 0 and "inactive" in out(r)


# ---- inert cases --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("event,payload", [
    ("UserPromptSubmit", {"prompt": "x"}),
    ("PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "python scripts/merge_pr.py 1"}}),
    ("Stop", {}),
])
def test_inert_for_a_session_that_does_not_hold_the_lead_lease(tmp_path: Path, event, payload) -> None:
    repo, fx = make_repo(tmp_path, OVERDUE)
    env = clean_env(tmp_path, fx, SDLC_MACHINE_ID="m1", SDLC_SESSION_ID="orch-other")
    r = hook(repo, env, payload, event)
    assert r.returncode == 0 and out(r).strip() == "" and "DENIED" not in err(r)


@pytest.mark.parametrize("mode", ["runtime", "assurance", "dev", ""])
@pytest.mark.parametrize("event,payload", [
    ("UserPromptSubmit", {"prompt": "x"}),
    ("PreToolUse", {"tool_name": "Bash", "tool_input": {"command": "python scripts/merge_pr.py 1"}}),
    ("Stop", {}),
])
def test_inert_in_runtime_assurance_and_invalid_modes(tmp_path: Path, mode, event, payload) -> None:
    repo, fx = make_repo(tmp_path, OVERDUE)
    env = clean_env(tmp_path, fx, AIOS_MODE=mode, **LEAD)
    r = hook(repo, env, payload, event)
    assert r.returncode == 0 and out(r).strip() == "" and err(r).strip() == ""


# ---- PreToolUse: enforcement --------------------------------------------------------------------------------------
@pytest.mark.parametrize("cmd", [
    "python scripts/merge_pr.py 12 --machine m2 --session s --kind story --ticket XAIOS-1",
    'python3 "scripts/merge_pr.py" 12',
    "python scripts/claim.py acquire XAIOS-9 --machine m2 --session s",
    "gh pr create --title x --body y",
    "git push -u origin story/XAIOS-9-foo",
    "git push",
    "cd x && git push origin HEAD:refs/heads/story/XAIOS-9-foo",
])
def test_overdue_denies_new_work_and_lists_the_items(lead, cmd: str) -> None:
    repo, _, env = lead
    r = bash(repo, env, cmd)
    assert r.returncode == 2
    assert "XAIOS-1 ready_for_gate" in err(r) and "comment 10" in err(r) and "OVERDUE" in err(r)


@pytest.mark.parametrize("sub", ["developer", "tester", "Developer"])
def test_overdue_denies_developer_and_tester_agents(lead, sub: str) -> None:
    repo, _, env = lead
    assert pre(repo, env, "Agent", {"subagent_type": sub, "prompt": "x"}).returncode == 2


@pytest.mark.parametrize("tool,tin", [
    ("Agent", {"subagent_type": "reporter", "prompt": "x"}),
    ("Read", {"file_path": "x"}),
    ("Write", {"file_path": ".tmp/x.md", "content": "y"}),
    ("mcp__x__y", {}),
])
def test_overdue_allows_other_tools(lead, tool, tin) -> None:
    repo, _, env = lead
    assert pre(repo, env, tool, tin).returncode == 0


@pytest.mark.parametrize("cmd", [
    "python ~/.ai-skills/jira/scripts/jira.py get XAIOS-1 --comments --ids --times",
    "python ~/.ai-skills/jira/scripts/jira.py comment XAIOS-1 --file .tmp/x.md",
    "python ~/.ai-skills/jira/scripts/jira.py transition XAIOS-1 'Awaiting Gate'",
    "python scripts/claim.py reap XAIOS-1",
    "python scripts/claim.py release XAIOS-1 --machine m2 --session s",
    "python scripts/claim.py heartbeat _lead --machine m2 --session s",
    "python scripts/emit_event.py gate_review --ticket XAIOS-1",
    "python scripts/gate_decision.py G2",
    "git push origin hk/m2-orch-1",
    "git push origin :claim/XAIOS-1",
])
def test_overdue_allows_everything_that_clears_the_inbox(lead, cmd: str) -> None:
    repo, _, env = lead
    r = bash(repo, env, cmd)
    assert r.returncode == 0, err(r)


def test_handled_item_lets_the_same_call_pass(tmp_path: Path) -> None:
    repo, fx = make_repo(tmp_path, OVERDUE)
    env = clean_env(tmp_path, fx, **LEAD)
    merge = "python scripts/merge_pr.py 7 --kind story"
    assert bash(repo, env, merge).returncode == 2
    # the lead posts the gate report and moves the ticket: the transition command is allowed and drops the cached scan
    write_fixture(fx, {"XAIOS-1": ticket("Awaiting Gate", comments=[comment(10, READY, 15), comment(11, REPORT, 0, AI_M2)])}, claims())
    assert bash(repo, env, "python ~/.ai-skills/jira/scripts/jira.py comment XAIOS-1 --file .tmp/r.md").returncode == 0
    assert bash(repo, env, merge).returncode == 0


def test_scan_result_is_cached_between_calls(lead, tmp_path: Path) -> None:
    repo, fx, env = lead
    assert bash(repo, env, "gh pr create").returncode == 2
    write_fixture(fx, CLEAN, claims())  # Jira changed, but a non-clearing call does not drop the cache
    assert bash(repo, env, "gh pr create").returncode == 2
    assert bash(repo, dict(env, LEAD_INBOX_CACHE_TTL="0"), "gh pr create").returncode == 0


def test_not_overdue_item_does_not_block(tmp_path: Path) -> None:
    repo, fx = make_repo(tmp_path, {"XAIOS-1": ticket(comments=[comment(10, READY, 4)])})
    env = clean_env(tmp_path, fx, **LEAD)
    assert bash(repo, env, "python scripts/merge_pr.py 7").returncode == 0


def test_check_failure_fails_open_with_a_visible_warning(tmp_path: Path) -> None:
    repo, fx = make_repo(tmp_path, OVERDUE)
    write_fixture(fx, OVERDUE, claims(), fail_jira=True)
    env = clean_env(tmp_path, fx, **LEAD)
    r = bash(repo, env, "python scripts/merge_pr.py 7")
    assert r.returncode == 0 and "CHECK FAILED" in err(r)
    assert hook(repo, env, {}, "Stop").returncode == 0


@pytest.mark.parametrize("agent_type", ["developer", "general-purpose", "reviewer"])
def test_subagent_calls_are_subject_to_the_same_overdue_rule(lead, agent_type: str) -> None:
    repo, _, env = lead
    assert bash(repo, env, "git push origin story/XAIOS-9", agent_id="a1", agent_type=agent_type).returncode == 2
    assert bash(repo, env, "python scripts/merge_pr.py 5", agent_id="a1", agent_type=agent_type).returncode == 2
    assert bash(repo, env, "make build", agent_id="a1", agent_type=agent_type).returncode == 0
    assert pre(repo, env, "Read", {"file_path": "x"}, agent_id="a1", agent_type=agent_type).returncode == 0


def test_unparseable_input_does_not_block(lead) -> None:
    import subprocess
    import sys

    from _lead_inbox_support import REPO

    repo, _, env = lead
    r = subprocess.run([sys.executable, str(REPO / ".claude" / "hooks" / "lead_inbox_hook.py")], input=b"{not json", capture_output=True,
                       env=dict(env, CLAUDE_PROJECT_DIR=str(repo)), timeout=60, check=False)
    assert r.returncode == 0


# ---- Stop ---------------------------------------------------------------------------------------------------------
def test_stop_is_blocked_while_overdue(lead) -> None:
    repo, _, env = lead
    r = hook(repo, env, {"stop_hook_active": False}, "Stop")
    assert r.returncode == 0
    d = json.loads(out(r))
    assert d["decision"] == "block" and "XAIOS-1 ready_for_gate" in d["reason"]


def test_stop_loop_guard_never_blocks_twice(lead) -> None:
    repo, _, env = lead
    r = hook(repo, env, {"stop_hook_active": True}, "Stop")
    assert r.returncode == 0 and out(r).strip() == ""


def test_stop_allowed_when_clean(tmp_path: Path) -> None:
    repo, fx = make_repo(tmp_path, CLEAN)
    r = hook(repo, clean_env(tmp_path, fx, **LEAD), {"stop_hook_active": False}, "Stop")
    assert r.returncode == 0 and out(r).strip() == ""
