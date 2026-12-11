"""XAIOS-132 reopen: allow-list parsing while frozen, release marker validity, record ledger, drafts-only writes."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from _lead_inbox_support import (
    NOW,
    WORKER_ID,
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


def tickets(n: int, first: int = 1, minutes: float = 15) -> dict:
    return {f"XAIOS-{first + i}": ticket(comments=[comment(100 + first + i, f"[{WORKER_ID}] ready for gate G2", minutes)]) for i in range(n)}


@pytest.fixture
def frozen(tmp_path: Path):
    repo, fx = make_repo(tmp_path, tickets(3))
    env = clean_env(tmp_path, fx, **LEAD)
    r = hook(repo, env, {"tool_name": "Read", "tool_input": {}}, "PreToolUse")  # Read is skipped; the next line really scans
    assert r.returncode == 0
    assert hook(repo, env, {"tool_name": "Bash", "tool_input": {"command": "echo x"}}, "PreToolUse").returncode == 0
    return repo, fx, env, tmp_path


def bash(repo, env, cmd, **extra):
    return hook(repo, env, {"tool_name": "Bash", "tool_input": {"command": cmd}, **extra}, "PreToolUse")


def write(repo, env, path, **extra):
    return hook(repo, env, {"tool_name": "Write", "tool_input": {"file_path": path, "content": "x"}, **extra}, "PreToolUse")


@pytest.mark.parametrize("cmd", [
    "cd .tmp && python scripts/claim.py reap XAIOS-1",                       # relative script resolved against the tracked directory
    "python ./scripts/../.tmp/claim.py reap X",
    "python scripts/claim.py --repo . acquire XAIOS-9",
    "python scripts/claim.py 'acquire' XAIOS-9",
    "python scripts/cla''im.py reap X",
    "python 'scripts/claim.py' reap X; echo done",                          # quoted whole word is fine, but ...
    "python scripts/claim.py reap X #",
    "python scripts/claim.py reap $X",
    "python scripts/claim.py reap X*",
    "python scripts/claim.py reap X > out.txt",
    "python scripts/claim.py reap X < in.txt",
    "python scripts/claim.py reap X\\ Y",
    "python -m scripts.claim reap X",
    "python -X dev scripts/claim.py reap X",
    "PYTHONPATH=. python scripts/claim.py reap X",
    "python scripts/claim.py reap X && python -c 'print(1)'",
    "python ~/.ai-skills/jira/scripts/../../x/jira.py get X",
    "python scripts/jira.py update X --summary y",
    "python scripts/jira.py delete X",
    "git -C /tmp status",
    "git -c core.pager=x log",
    "git --git-dir=/tmp/x log",
    "git diff --output=out.txt",
    "git log --output out.txt",
    "git push origin hk/x",
    "git checkout main",
    "cat x | tee y",
    "ls -R > /tmp/x",
    "grep -r foo . --include=*.py",
    "cat $(ls)",
    "cat `ls`",
    "echo ${HOME}",
    "find . -delete",
    "find . -exec rm {} ;",
    "rg --pre ./x foo",
    "sort -o x y",
    "env python scripts/claim.py reap X",
    "xargs rm",
    "node -e 'x'",
    "perl -e 'x'",
    "sh -c 'ls'",
    "powershell -Command ls",
    "cat <<EOF\nx\nEOF",
])
def test_frozen_bash_is_an_allow_list(frozen, cmd: str) -> None:
    repo, _, env, _ = frozen
    r = bash(repo, env, cmd)
    # `python 'scripts/claim.py' reap X; echo done`: the quoted word is fine and `echo` is read-only: the only allowed one
    if cmd == "python 'scripts/claim.py' reap X; echo done":
        assert r.returncode == 0
    else:
        assert r.returncode == 2, cmd


@pytest.mark.parametrize("cmd", [
    "python scripts/claim.py reap XAIOS-1",
    "python3 ./scripts/claim.py heartbeat _lead --machine m2 --session s",
    "python scripts/../scripts/claim.py list",
    "cd scripts && python claim.py list",
    "python scripts/emit_event.py lead_ack --ticket XAIOS-1",
    "python ~/.ai-skills/jira/scripts/jira.py transition XAIOS-1 'Awaiting Gate'",
    "python ~/.ai-skills/jira/scripts/jira.py get XAIOS-1 --comments --ids --times | python scripts/gate_decision.py G2",
    "git log --oneline -5",
    "git fetch origin && git diff --stat",
    "grep -n foo README.md 2>/dev/null",
    "cat metrics/events/a.jsonl | head -3",
])
def test_frozen_bash_allowed_forms(frozen, cmd: str) -> None:
    repo, _, env, _ = frozen
    r = bash(repo, env, cmd)
    assert r.returncode == 0, (cmd, r.stderr.decode("utf-8"))


@pytest.mark.parametrize("path,ok", [
    (".tmp/drafts/c.md", True), (".tmp/drafts/sub/c.txt", True), (".tmp/drafts/c.md.sh", False), (".tmp/drafts/c.py", False),
    (".tmp/drafts/c", False), (".tmp/drafts/../c.md", False), (".tmp/drafts//../../scripts/x.md", False), ("./.tmp/drafts/c.md", True),
    (".tmp/./drafts/c.md", True), ("docs/a.md", False), (".tmp/c.md", False), (".tmp/events/c.md", False), (".tmp/lead_inbox/c.md", False),
    ("metrics/events/c.md", False), (".tmp/drafts/c.md/../../../x.md", False),
])
def test_frozen_writes_only_to_the_drafts_directory(frozen, path: str, ok: bool) -> None:
    repo, _, env, _ = frozen
    assert (write(repo, env, path).returncode == 0) is ok, path


def test_frozen_write_through_a_symlink_out_of_drafts_is_denied(frozen) -> None:
    repo, _, env, _ = frozen
    drafts = repo / ".tmp" / "drafts"
    drafts.mkdir(parents=True)
    try:
        os.symlink(repo / "scripts", drafts / "link", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not available")
    assert write(repo, env, ".tmp/drafts/link/x.md").returncode == 2


# ---- release marker ------------------------------------------------------------------------------------------------
def put_marker(tmp_path: Path, released_at: float, mtime: float, session: str = SESSION, name: str = SESSION) -> Path:
    d = tmp_path / "freeze"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{name}.released"
    p.write_text(json.dumps({"session": session, "released_at": released_at}), encoding="utf-8")
    os.utime(p, (mtime, mtime))
    return p


def test_marker_written_before_the_freeze_is_ignored_and_reported(frozen) -> None:
    repo, _, env, tmp_path = frozen
    # the miss events are stamped NOW; a marker made earlier (pre-written by the lead) must not release anything
    put_marker(tmp_path, released_at=NOW + 10 ** 6, mtime=NOW - 600)
    assert bash(repo, env, "mkdir x").returncode == 2
    out = hook(repo, env, {"prompt": "x"}, "UserPromptSubmit").stdout.decode("utf-8")
    assert "LEAD FROZEN" in out and "release marker ignored: created before freeze" in out


def test_marker_with_old_content_timestamp_is_ignored_even_if_the_file_is_new(frozen) -> None:
    repo, _, env, tmp_path = frozen
    put_marker(tmp_path, released_at=NOW - 600, mtime=NOW + 5)
    assert bash(repo, env, "mkdir x").returncode == 2


def test_marker_naming_another_session_is_ignored(frozen) -> None:
    repo, _, env, tmp_path = frozen
    put_marker(tmp_path, released_at=NOW + 5, mtime=NOW + 5, session="orch-other")
    assert bash(repo, env, "mkdir x").returncode == 2


def test_marker_created_after_the_freeze_releases(frozen) -> None:
    repo, _, env, tmp_path = frozen
    put_marker(tmp_path, released_at=NOW + 5, mtime=NOW + 5)
    assert bash(repo, env, "mkdir x").returncode == 0


def test_deleting_state_and_buffer_does_not_reset_the_count(frozen) -> None:
    repo, _, env, _ = frozen
    for p in (repo / ".tmp").rglob("*"):
        if p.is_file():
            p.unlink()
    assert bash(repo, env, "mkdir x").returncode == 2                       # the out-of-repo ledger remembers
    out = hook(repo, env, {"prompt": "x"}, "UserPromptSubmit").stdout.decode("utf-8")
    assert "RECORD MISMATCH" in out and "LEAD FROZEN" in out


def test_ledger_directory_is_protected_like_the_marker_directory(frozen) -> None:
    repo, _, env, tmp_path = frozen
    assert bash(repo, env, f"rm -rf {tmp_path}/freeze-ledger").returncode == 2
    assert write(repo, env, str(tmp_path / "freeze-ledger" / "S.misses.json")).returncode == 2


# ---- overdue: parsed deny logic ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("cmd", [
    "gh -R org/repo pr create --fill", "gh.exe pr create", "GH PR CREATE", "gh --repo a/b pr   create", "gh api repos/o/r/pulls -f title=x",
    "git -C . push origin story/x", "git.exe push origin story/x", "git -c user.name=x push", "GIT PUSH origin story/x", "git push origin HEAD # hk/x",
    "git push origin HEAD claim/X", "git push --all origin", "git push", "git push origin", "git push origin hk/x:story/y",
    "python scripts/Merge_PR.py 5", "python scripts/mer''ge_pr.py 5", "python scripts/merg*_pr.py 5", "x=merge; python scripts/${x}_pr.py 5",
    "python scripts/cl*im.py acquire X", "python scripts/claim.py a''cquire X", "python scripts/claim.py ac\\quire X",
    "python -c \"import runpy;runpy.run_path('scripts/'+'merge'+'_pr.py')\"", "bash -c 'x'", "sh -c 'echo'", "python .tmp/x.py", "bash .tmp/x.sh",
])
def test_overdue_parsed_deny(tmp_path: Path, cmd: str) -> None:
    repo, fx = make_repo(tmp_path, tickets(1))
    env = clean_env(tmp_path, fx, **LEAD)
    assert bash(repo, env, cmd).returncode == 2, cmd


@pytest.mark.parametrize("cmd", [
    "git push origin hk/m2-s", "git push -u origin hk/x", "git push origin :claim/XAIOS-1", "git push origin HEAD:refs/heads/claim/X", "git -C . status",
    "gh pr list", "gh -R a/b pr view 5", "gh api repos/o/r/pulls --method GET", "make build", "python -m pytest -q", "ls .tmp/events/*.jsonl",
    "python -c \"import json,sys; print(json.load(sys.stdin))\"",
])
def test_overdue_does_not_over_block(tmp_path: Path, cmd: str) -> None:
    repo, fx = make_repo(tmp_path, tickets(1))
    env = clean_env(tmp_path, fx, **LEAD)
    assert bash(repo, env, cmd).returncode == 0, cmd


# ---- protected paths in every spelling -----------------------------------------------------------------------------------
@pytest.mark.parametrize("cmd", [
    "rm metrics//events/a.jsonl", "rm metrics/./events/a.jsonl", "cd metrics && rm events/a.jsonl", "cd .tmp && rm -rf lead_inbox",
    "find metrics/events -name '*.jsonl' -delete", "sort -o metrics/events/a.jsonl /dev/null", "git diff --output=metrics/events/a.jsonl",
    "perl -e 'unlink glob q(metrics/events/*)'", "python -c \"import shutil;shutil.rmtree('metrics/'+'events')\"",
    "mkdir -p ~/.claude/aios-lead-''freeze", "d=aios-lead; mkdir -p ~/.claude/${d}-freeze", "python scripts/lead_unfr*.py S1",
])
def test_protected_paths_in_odd_spellings(tmp_path: Path, cmd: str) -> None:
    repo, fx = make_repo(tmp_path, {})
    env = clean_env(tmp_path, fx, **LEAD)
    assert bash(repo, env, cmd).returncode == 2, cmd


def test_claims_unreadable_from_the_start_is_reported_and_logged(tmp_path: Path) -> None:
    repo, fx = make_repo(tmp_path, {})
    write_fixture(fx, {}, claims(), fail_claims=True)
    env = clean_env(tmp_path, fx, **LEAD)
    out = hook(repo, env, {"prompt": "x"}, "UserPromptSubmit").stdout.decode("utf-8")
    assert "CHECK FAILED (claims unreadable" in out
    assert "claims unreadable" in (repo / ".tmp" / "lead_inbox" / "check_failed.log").read_text(encoding="utf-8")
    # a session that is known NOT to be the lead stays silent
    write_fixture(fx, {}, claims(lead=("m1", "x")))
    assert hook(repo, env, {"prompt": "x"}, "UserPromptSubmit").stdout.decode("utf-8").strip() == ""
