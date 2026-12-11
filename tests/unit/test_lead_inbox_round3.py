"""XAIOS-132 round 3: lateness clock of a new lead, clearing rules, scan deadline, explicit worker requests."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest
from _lead_inbox_support import (
    AI_M1,
    AI_M2,
    LEAD_ID,
    NOW,
    REPO,
    WORKER_ID,
    buffered_events,
    claims,
    clean_env,
    comment,
    hook,
    make_repo,
    run_inbox,
    ticket,
    ts,
    write_fixture,
)

LEAD = {"SDLC_MACHINE_ID": "m2", "SDLC_SESSION_ID": "orch-20261209-3ec8"}
READY = f"[{WORKER_ID}] ready for gate G2"


def old_pending(n: int = 3, minutes_ago: float = 60) -> dict:
    return {f"XAIOS-{1 + i}": ticket(comments=[comment(100 + i, READY, minutes_ago)]) for i in range(n)}


# ---- 2. the clock of a new lead session ------------------------------------------------------------------------------------
def test_new_lead_session_is_not_charged_for_what_waited_before_it_took_the_lead(tmp_path: Path) -> None:
    repo, fx = make_repo(tmp_path, old_pending(), claims(started=None))      # a claim without a start time: first scan is the start
    env = clean_env(tmp_path, fx, **LEAD)
    code, d = run_inbox(repo, env)
    assert code == 0 and len(d["items"]) == 3 and d["overdue"] == []         # shown, not overdue
    assert all(i["minutes"] == 0.0 for i in d["items"])
    assert buffered_events(repo) == []                                       # no lead_miss
    # 9 minutes later: still inside the window
    code, d = run_inbox(repo, dict(env, LEAD_INBOX_NOW=str(NOW + 9 * 60)))
    assert code == 0 and buffered_events(repo) == []
    # 11 minutes after the first scan, still unhandled: now they are misses
    code, d = run_inbox(repo, dict(env, LEAD_INBOX_NOW=str(NOW + 11 * 60)))
    assert code == 1 and len(d["overdue"]) == 3 and len(buffered_events(repo)) == 3


def test_the_claims_start_time_is_used_when_it_exists(tmp_path: Path) -> None:
    repo, fx = make_repo(tmp_path, old_pending(), claims(started=NOW - 4 * 60))
    env = clean_env(tmp_path, fx, **LEAD)
    code, d = run_inbox(repo, env)
    assert code == 0 and {i["minutes"] for i in d["items"]} == {4.0}
    code, d = run_inbox(repo, dict(env, LEAD_INBOX_NOW=str(NOW + 7 * 60)))
    assert code == 1 and len(d["overdue"]) == 3                             # 11 minutes since the lead took `_lead`


def test_a_comment_written_after_the_lead_started_counts_from_the_comment(tmp_path: Path) -> None:
    t = {"XAIOS-1": ticket(comments=[comment(100, READY, 15)])}
    repo, fx = make_repo(tmp_path, t, claims(started=NOW - 3600))
    code, d = run_inbox(repo, clean_env(tmp_path, fx, **LEAD))
    assert code == 1 and d["items"][0]["minutes"] == 15.0


def test_the_first_scan_time_survives_deleting_the_state_file(tmp_path: Path) -> None:
    repo, fx = make_repo(tmp_path, old_pending(1), claims(started=None))
    env = clean_env(tmp_path, fx, **LEAD)
    run_inbox(repo, env)
    for p in (repo / ".tmp" / "lead_inbox").glob("*"):
        p.unlink()
    code, _d = run_inbox(repo, dict(env, LEAD_INBOX_NOW=str(NOW + 11 * 60)))
    assert code == 1                                                         # the out-of-repo ledger still knew when the session began


# ---- 3. clearing a ready_for_gate ------------------------------------------------------------------------------------------
def test_a_later_lead_comment_clears_a_ready_item_a_worker_comment_does_not(tmp_path: Path) -> None:
    repo, fx = make_repo(tmp_path, {
        "XAIOS-1": ticket(comments=[comment(1, READY, 30), comment(2, f"[{LEAD_ID}] looking at it", 20, AI_M2)]),
        "XAIOS-2": ticket(comments=[comment(3, READY, 30), comment(4, f"[{WORKER_ID}] still waiting", 20, AI_M1)]),
        "XAIOS-3": ticket(comments=[comment(5, f"[{LEAD_ID}] earlier note", 40, AI_M2), comment(6, READY, 30)]),   # lead comment BEFORE the ready
    })
    code, d = run_inbox(repo, clean_env(tmp_path, fx, **LEAD), "--no-record")
    assert sorted(i["ticket"] for i in d["items"]) == ["XAIOS-2", "XAIOS-3"] and code == 1


def history(status_from: str, status_to: str, minutes_ago: float) -> list:
    return [{"at": ts(minutes_ago), "by": AI_M2, "changes": [{"field": "status", "from": status_from, "to": status_to}]}]


@pytest.mark.parametrize("to", ["Blocked", "進行中 reopened", "Awaiting Gate", "Done"])
def test_a_status_change_after_the_ready_comment_clears_it(tmp_path: Path, to: str) -> None:
    t = ticket(status="Blocked" if to == "Blocked" else to, comments=[comment(1, READY, 30)])
    t["history"] = history("進行中", t["status"], 20)
    repo, fx = make_repo(tmp_path, {"XAIOS-1": t})
    code, d = run_inbox(repo, clean_env(tmp_path, fx, **LEAD), "--no-record")
    assert code == 0 and d["items"] == [], to


def test_a_status_change_before_the_ready_comment_or_none_does_not_clear(tmp_path: Path) -> None:
    a = ticket(status="進行中", comments=[comment(1, READY, 30)])
    a["history"] = history("Ready", "進行中", 50)                               # moved INTO the current status before the comment
    b = ticket(status="進行中", comments=[comment(2, READY, 30)])               # no history at all
    c = ticket(status="進行中", comments=[comment(3, READY, 30)])
    c["history"] = history("進行中", "Blocked", 20) + history("Blocked", "進行中", 10)   # left and came back: still the same status
    repo, fx = make_repo(tmp_path, {"XAIOS-1": a, "XAIOS-2": b, "XAIOS-3": c})
    code, d = run_inbox(repo, clean_env(tmp_path, fx, **LEAD), "--no-record")
    assert code == 1 and sorted(i["ticket"] for i in d["items"]) == ["XAIOS-1", "XAIOS-2", "XAIOS-3"]


# ---- 4. the scan deadline and the negative cache ---------------------------------------------------------------------------
def prompt(repo, env):
    t0 = time.monotonic()
    r = hook(repo, env, {}, "UserPromptSubmit")
    return r, time.monotonic() - t0


def test_a_hung_jira_ends_at_the_deadline_is_cached_and_keeps_the_known_open_items(tmp_path: Path) -> None:
    tickets = {"XAIOS-1": ticket(comments=[comment(1, READY, 15)])}
    repo, fx = make_repo(tmp_path, tickets)
    env = clean_env(tmp_path, fx, LEAD_INBOX_CACHE_TTL="0", **LEAD)
    r, _ = prompt(repo, env)
    assert b"XAIOS-1" in r.stdout and b"OVERDUE" in r.stdout                 # one good scan: the open item is known
    write_fixture(fx, tickets, claims(), fail_jira=False)
    data = json.loads(fx.read_text(encoding="utf-8"))
    data["delay_jira"] = 60
    fx.write_text(json.dumps(data), encoding="utf-8")
    slow_env = dict(env, LEAD_INBOX_SCAN_DEADLINE="1", LEAD_INBOX_CACHE_TTL="60")
    r, took = prompt(repo, slow_env)
    assert took < 20, took                                                    # bounded by the deadline, not by the 60 s Jira
    out = r.stdout.decode("utf-8")
    assert "CHECK FAILED" in out and "deadline" in out and "XAIOS-1" in out   # visible failure, the last known open item is kept
    # the next calls reuse the negative entry: they do not wait for the deadline again
    t0 = time.monotonic()
    r2 = hook(repo, slow_env, {"tool_name": "Bash", "tool_input": {"command": "python scripts/merge_pr.py 5"}}, "PreToolUse")
    assert time.monotonic() - t0 < 0.9 * took or took < 2
    assert r2.returncode == 2                                                 # still overdue from the kept item
    cache = json.loads((repo / ".tmp" / "lead_inbox" / "cache.json").read_text(encoding="utf-8"))
    assert cache["negative"] is True and "deadline" in cache["result"]["check_failed"]


def test_the_deadline_also_covers_the_claims_call(tmp_path: Path) -> None:
    repo, fx = make_repo(tmp_path, {})
    env = clean_env(tmp_path, fx, LEAD_INBOX_SCAN_DEADLINE="1", **LEAD)
    data = json.loads(fx.read_text(encoding="utf-8"))
    data["delay_jira"] = 60
    fx.write_text(json.dumps(data), encoding="utf-8")
    t0 = time.monotonic()
    code, d = run_inbox(repo, env)
    assert time.monotonic() - t0 < 20 and code == 3 and "deadline" in d["check_failed"]


# ---- 6. a worker_request is an explicit request to the lead -----------------------------------------------------------------
@pytest.mark.parametrize("text", [
    "請 lead 在逾時後 reap",
    "請 lead 於 60 分鐘後清理（reap）該 claim 分支",
    "lead 請 reap XAIOS-5 的 claim",
    "asking the lead to reap my branch",
    "Ask the lead to release XAIOS-5",
    "lead, please reap claim/XAIOS-5",
    "done with the work.\nLead: reap claim/XAIOS-5",
])
def test_explicit_requests_to_the_lead_are_items(text: str) -> None:
    sys.path.insert(0, str(REPO / "scripts"))
    import lead_inbox
    assert lead_inbox.REQUEST_RE.search(text), text


@pytest.mark.parametrize("text", [
    "I released my claim, lead can merge",
    "the lead should release XAIOS-5",
    "released claim/XAIOS-5; the lead session already reaped it",
    "ready, lead decides the gate",
    "I asked nobody; lead was not involved",
    "the lead: not me, said the reviewer",
    "please decide",
])
def test_mentions_of_the_lead_are_not_requests(text: str) -> None:
    sys.path.insert(0, str(REPO / "scripts"))
    import lead_inbox
    assert not lead_inbox.REQUEST_RE.search(text), text


def test_a_real_m1_request_is_an_item_and_a_mention_is_not(tmp_path: Path) -> None:
    repo, fx = make_repo(tmp_path, {
        "XAIOS-1": ticket(comments=[comment(1, f"[{WORKER_ID}] 已 release；請 lead 於 60 分鐘後清理（reap）該 claim 分支", 15)]),
        "XAIOS-2": ticket(comments=[comment(2, f"[{WORKER_ID}] I released my claim, lead can merge", 15)]),
    })
    code, d = run_inbox(repo, clean_env(tmp_path, fx, **LEAD), "--no-record")
    assert [(i["ticket"], i["kind"]) for i in d["items"]] == [("XAIOS-1", "worker_request")] and code == 1
