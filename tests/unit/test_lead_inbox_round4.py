"""XAIOS-132 round 4: only the LEAD's status change clears a ready item; --history may be missing; the other-gate test, replaced."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from _lead_inbox_support import (
    AI_M1,
    AI_M2,
    LEAD_ID,
    NOW,
    REPO,
    WORKER_ID,
    claims,
    clean_env,
    comment,
    make_repo,
    run_inbox,
    ticket,
    ts,
)

LEAD = {"SDLC_MACHINE_ID": "m2", "SDLC_SESSION_ID": "orch-20261209-3ec8"}
READY = f"[{WORKER_ID}] ready for gate G2"


def history_by(who: str, status_from: str, status_to: str, minutes_ago: float) -> list:
    """Real jira-skill shape; the timestamp carries a +0800 offset."""
    at = datetime.fromtimestamp(NOW - minutes_ago * 60, tz=timezone(timedelta(hours=8))).strftime("%Y-%m-%dT%H:%M:%S.000+0800")
    return [{"at": at, "by": who, "byName": "x", "changes": [{"field": "status", "from": status_from, "to": status_to}]}]


def test_a_worker_moving_its_own_ticket_after_its_ready_comment_does_not_clear_it(tmp_path: Path) -> None:
    t = ticket(status="In Review", comments=[comment(1, READY, 30)])
    t["history"] = history_by(AI_M1, "進行中", "In Review", 20)
    repo, fx = make_repo(tmp_path, {"XAIOS-1": t})
    code, d = run_inbox(repo, clean_env(tmp_path, fx, **LEAD), "--no-record")
    assert code == 1 and [i["kind"] for i in d["items"]] == ["ready_for_gate"]


def test_the_lead_moving_the_ticket_clears_it_and_a_move_before_the_comment_is_irrelevant(tmp_path: Path) -> None:
    lead_moved = ticket(status="Blocked", comments=[comment(1, READY, 30)])
    lead_moved["history"] = history_by(AI_M2, "進行中", "Blocked", 20)
    moved_before = ticket(status="In Review", comments=[comment(2, READY, 30)])
    moved_before["history"] = history_by(AI_M2, "進行中", "In Review", 50)
    worker_then_lead = ticket(status="Blocked", comments=[comment(3, READY, 30)])
    worker_then_lead["history"] = history_by(AI_M1, "進行中", "In Review", 25) + history_by(AI_M2, "In Review", "Blocked", 10)
    repo, fx = make_repo(tmp_path, {"XAIOS-1": lead_moved, "XAIOS-2": moved_before, "XAIOS-3": worker_then_lead})
    code, d = run_inbox(repo, clean_env(tmp_path, fx, **LEAD), "--no-record")
    assert sorted(i["ticket"] for i in d["items"]) == ["XAIOS-2"] and code == 1


def test_a_later_lead_comment_including_another_gates_report_clears_a_ready_item(tmp_path: Path) -> None:
    # replaces test_gate_report_of_the_other_gate_does_not_clear: since round 3 any later comment of the lead answers the ready comment
    g1 = f"[GATE REPORT G1] XAIOS-1\n[{LEAD_ID}]"
    repo, fx = make_repo(tmp_path, {"XAIOS-1": ticket(comments=[comment(10, READY, 20), comment(11, g1, 5, AI_M2)])})
    code, d = run_inbox(repo, clean_env(tmp_path, fx, **LEAD), "--no-record")
    assert code == 0 and d["items"] == []


FAKE_JIRA = '''import json, sys
if "--history" in sys.argv:
    sys.stderr.write("usage: jira.py get [-h] key\\njira.py: error: unrecognized arguments: --history\\n")
    sys.exit(2)
print(json.dumps({"key": "XAIOS-1", "status": "進行中", "labels": [], "comments": [
    {"id": "1", "author": "w", "authorId": "%s", "text": "[%s] ready for gate G2", "created": "%s", "updated": "%s"}]}))
'''


def test_a_jira_skill_without_history_falls_back_to_the_comment_rule_with_a_note(tmp_path: Path) -> None:
    sys.path.insert(0, str(REPO / "scripts"))
    import lead_inbox

    fake = tmp_path / "fakejira.py"
    fake.write_text(FAKE_JIRA % (AI_M1, WORKER_ID, ts(30), ts(30)), encoding="utf-8")
    cli = lead_inbox.JiraCli(cmd=f'"{sys.executable}" "{fake}"')
    cli.search = lambda jql: [{"key": "XAIOS-1", "status": "進行中"}]
    res = lead_inbox.scan(cli, lambda: claims(), {AI_M1, AI_M2}, {"Done"}, NOW, None, {"m2": AI_M2})
    assert res["check_failed"] is None
    assert [i["kind"] for i in res["items"]] == ["ready_for_gate"] and res["overdue"]
    assert any("--history" in n for n in res["notes"])
