"""XAIOS-132 steps 1 and 2: lead inbox detection and the lead_miss record. Fixtures only, tmp_path only."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from _lead_inbox_support import (
    AI_M1,
    AI_M2,
    HUMAN,
    LEAD_ID,
    WORKER_ID,
    buffered_events,
    claims,
    clean_env,
    comment,
    make_repo,
    run_inbox,
    ticket,
    write_fixture,
)

READY_G2 = f"[{WORKER_ID}] ready for gate G2 (PR 99)"
GATE_REPORT_G2 = f"[GATE REPORT G2] XAIOS-1\n[{LEAD_ID}] report"


def scan(tmp_path: Path, tickets, claim_data=None, record=True, **kw):
    repo, fx = make_repo(tmp_path, tickets, claim_data)
    env = clean_env(tmp_path, fx, **kw)
    code, out = run_inbox(repo, env, *([] if record else ["--no-record"]))
    return repo, fx, env, code, out


def kinds(out):
    return sorted((i["ticket"], i["kind"], i["overdue"]) for i in out["items"])


def test_missed_ready_comment_is_detected_overdue(tmp_path: Path) -> None:
    t = {"XAIOS-1": ticket(comments=[comment(10, READY_G2, 15)])}
    _, _, _, code, out = scan(tmp_path, t)
    assert code == 1
    assert kinds(out) == [("XAIOS-1", "ready_for_gate", True)]
    item = out["items"][0]
    assert item["comment_id"] == "10" and item["minutes"] == 15.0 and out["overdue"] == ["XAIOS-1:10:ready_for_gate"]


def test_ready_comment_under_threshold_is_listed_but_not_overdue(tmp_path: Path) -> None:
    t = {"XAIOS-1": ticket(comments=[comment(10, READY_G2, 4)])}
    _, _, _, code, out = scan(tmp_path, t)
    assert code == 0
    assert kinds(out) == [("XAIOS-1", "ready_for_gate", False)]


def test_threshold_is_exactly_ten_minutes_and_overridable(tmp_path: Path) -> None:
    t = {"XAIOS-1": ticket(comments=[comment(10, READY_G2, 10)])}
    _, _, _, code, out = scan(tmp_path, t)
    assert code == 0 and out["items"][0]["overdue"] is False  # "more than 10 minutes"
    _, _, _, code, out = scan(tmp_path / "b", t, LEAD_INBOX_OVERDUE_MINUTES=5)
    assert code == 1


def test_gate_report_after_ready_clears_it(tmp_path: Path) -> None:
    t = {"XAIOS-1": ticket("Awaiting Gate", comments=[comment(10, READY_G2, 20), comment(11, GATE_REPORT_G2, 5, AI_M2)])}
    _, _, _, code, out = scan(tmp_path, t)
    assert code == 0 and out["items"] == []


def test_gate_report_of_the_other_gate_by_a_non_lead_does_not_clear(tmp_path: Path) -> None:
    # round 3: a comment of the LEAD after the ready comment clears it whatever it says; a report-looking comment of someone else does not
    g1 = f"[GATE REPORT G1] XAIOS-1\n[{WORKER_ID}]"
    t = {"XAIOS-1": ticket(comments=[comment(10, READY_G2, 20), comment(11, g1, 5, AI_M1)])}
    _, _, _, code, _ = scan(tmp_path, t)
    assert code == 1


def test_awaiting_gate_and_done_tickets_are_not_listed(tmp_path: Path) -> None:
    t = {"XAIOS-1": ticket("Awaiting Gate", comments=[comment(10, READY_G2, 30)]), "XAIOS-2": ticket("完成", comments=[comment(11, READY_G2, 30)])}
    _, _, _, code, out = scan(tmp_path, t)
    assert code == 0 and out["items"] == []


def test_ready_phrase_is_case_insensitive_and_lead_comments_do_not_count(tmp_path: Path) -> None:
    t = {"XAIOS-1": ticket(comments=[comment(10, f"[{WORKER_ID}] READY FOR GATE g1", 30)]),
         "XAIOS-2": ticket(comments=[comment(11, f"[{LEAD_ID}] noted: the worker is ready for gate G1", 30, AI_M2)])}
    _, _, _, code, out = scan(tmp_path, t)
    assert code == 1 and kinds(out) == [("XAIOS-1", "ready_for_gate", True)]


def test_human_reply_and_worker_reap_request_are_both_detected(tmp_path: Path) -> None:
    t = {"XAIOS-5": ticket("Blocked", ["human-input"], [comment(20, "[lead] question", 60, AI_M2, "AI team2"), comment(21, "answer: yes", 25, HUMAN, "Boris Lin")]),
         "XAIOS-6": ticket(comments=[comment(30, f"[{WORKER_ID}] 請 lead reap claim/XAIOS-6", 12)])}
    _, _, _, code, out = scan(tmp_path, t)
    assert code == 1
    assert kinds(out) == [("XAIOS-5", "human_reply", True), ("XAIOS-6", "worker_request", True)]


def test_human_reply_answered_by_an_ai_comment_is_cleared(tmp_path: Path) -> None:
    t = {"XAIOS-5": ticket("Blocked", ["spec-pr"], [comment(21, "answer", 40, HUMAN, "Boris"), comment(22, f"[{LEAD_ID}] ack", 30, AI_M2)])}
    _, _, _, code, out = scan(tmp_path, t)
    assert code == 0 and out["items"] == []


def test_human_comment_on_ticket_without_human_label_is_not_an_item(tmp_path: Path) -> None:
    t = {"XAIOS-5": ticket(comments=[comment(21, "fyi", 40, HUMAN, "Boris")])}
    _, _, _, _, out = scan(tmp_path, t)
    assert out["items"] == []


def test_worker_request_variants_and_later_lead_reply(tmp_path: Path) -> None:
    t = {"XAIOS-6": ticket(comments=[comment(30, f"[{WORKER_ID}] lead please decide the scope", 30)]),
         "XAIOS-7": ticket(comments=[comment(31, f"[{WORKER_ID}] 請lead release it", 30), comment(32, f"[{LEAD_ID}] done", 20, AI_M2)]),
         "XAIOS-8": ticket(comments=[comment(33, f"[{WORKER_ID}] just a progress note", 30)])}
    _, _, _, _, out = scan(tmp_path, t)
    assert kinds(out) == [("XAIOS-6", "worker_request", True)]


def test_stale_claim_of_another_machine_on_done_ticket(tmp_path: Path) -> None:
    other = {"key": "XAIOS-9", "machine": "m1", "session": "orch-x", "sha": "bbbb", "age_min": 90.0, "stale": True}
    mine = {"key": "XAIOS-10", "machine": "m2", "session": "orch-y", "sha": "cccc", "age_min": 90.0, "stale": True}
    fresh = {"key": "XAIOS-11", "machine": "m1", "session": "orch-x", "sha": "dddd", "age_min": 5.0, "stale": False}
    t = {"XAIOS-9": ticket("完成"), "XAIOS-10": ticket("完成"), "XAIOS-11": ticket("完成")}
    _, _, _, code, out = scan(tmp_path, t, claims(others=[other, mine, fresh]))
    assert code == 1 and kinds(out) == [("XAIOS-9", "stale_claim_done", True)]


def test_stale_claim_on_open_ticket_is_not_an_item(tmp_path: Path) -> None:
    other = {"key": "XAIOS-9", "machine": "m1", "session": "orch-x", "sha": "bbbb", "age_min": 90.0, "stale": True}
    _, _, _, code, out = scan(tmp_path, {"XAIOS-9": ticket("進行中")}, claims(others=[other]))
    assert code == 0 and out["items"] == []


def test_old_history_beyond_lookback_is_ignored(tmp_path: Path) -> None:
    t = {"XAIOS-1": ticket(comments=[comment(10, READY_G2, 60 * 24 * 5)])}
    _, _, _, code, out = scan(tmp_path, t)
    assert code == 0 and out["items"] == []


def test_clean_inbox_exit_zero(tmp_path: Path) -> None:
    _, _, _, code, out = scan(tmp_path, {"XAIOS-1": ticket()})
    assert code == 0 and out["items"] == [] and out["check_failed"] is None


@pytest.mark.parametrize("what", ["fail_jira", "fail_claims"])
def test_unreachable_source_is_check_failed_with_its_own_exit_code(tmp_path: Path, what: str) -> None:
    repo, fx = make_repo(tmp_path, {"XAIOS-1": ticket()})
    write_fixture(fx, {"XAIOS-1": ticket()}, claims(), **{what: True})
    code, out = run_inbox(repo, clean_env(tmp_path, fx))
    assert code == 3 and out["check_failed"] and out["items"] == []
    assert code not in (0, 1)


def test_check_failed_never_hides_overdue_items_found(tmp_path: Path) -> None:
    t = {"XAIOS-1": ticket(comments=[comment(10, READY_G2, 30)])}
    repo, fx = make_repo(tmp_path, t)
    write_fixture(fx, t, claims(), fail_claims=True)
    code, out = run_inbox(repo, clean_env(tmp_path, fx))
    assert code == 1 and out["check_failed"] and out["overdue"]


def test_lead_and_worker_are_told_apart_by_claim_holder_not_by_account(tmp_path: Path) -> None:
    # same Jira account for lead and worker: only the agent-id prefix differs
    t = {"XAIOS-1": ticket(comments=[comment(10, READY_G2, 30, AI_M2), comment(11, f"[{WORKER_ID}] looking", 20, AI_M2)])}
    _, _, _, code, out = scan(tmp_path, t)
    assert code == 1 and kinds(out) == [("XAIOS-1", "ready_for_gate", True)]
    # ... and the same account with the LEAD's agent-id after the ready comment answers it (round 3)
    t = {"XAIOS-1": ticket(comments=[comment(10, READY_G2, 30, AI_M2), comment(11, f"[{LEAD_ID}] looking", 20, AI_M2)])}
    assert scan(tmp_path / "b", t)[3] == 0


# ---- step 2: lead_miss -------------------------------------------------------------------------------------------
def test_first_detection_records_one_lead_miss_and_never_again(tmp_path: Path) -> None:
    t = {"XAIOS-1": ticket(comments=[comment(10, READY_G2, 15)])}
    repo, _fx, env, code, _ = scan(tmp_path, t)
    assert code == 1
    evs = buffered_events(repo)
    assert len(evs) == 1
    e = evs[0]
    assert e["ticket"] == "XAIOS-1" and e["data"]["kind"] == "ready_for_gate" and e["data"]["minutes_late"] == 15.0
    assert e["machine"] == "m2" and e["session"] == "orch-20261209-3ec8" and e["data"]["item"] == "XAIOS-1:10:ready_for_gate"
    for _ in range(3):
        run_inbox(repo, env)
    assert len(buffered_events(repo)) == 1


def test_not_yet_overdue_item_is_not_recorded(tmp_path: Path) -> None:
    repo, *_ = scan(tmp_path, {"XAIOS-1": ticket(comments=[comment(10, READY_G2, 3)])})
    assert buffered_events(repo) == []


def test_idempotent_even_when_state_file_and_buffer_are_gone_but_flushed_events_exist(tmp_path: Path) -> None:
    t = {"XAIOS-1": ticket(comments=[comment(10, READY_G2, 15)])}
    repo, _fx, env, _, _ = scan(tmp_path, t)
    ev = buffered_events(repo)[0]
    # flush moved the buffer into metrics/events; the state file is gone
    (repo / "metrics" / "events").mkdir(parents=True)
    (repo / "metrics" / "events" / "XAIOS-1.m2.jsonl").write_text(json.dumps(ev) + "\n", encoding="utf-8")
    for p in (repo / ".tmp").rglob("*"):
        if p.is_file():
            p.unlink()
    run_inbox(repo, env)
    assert buffered_events(repo) == []


def test_no_record_flag_writes_nothing(tmp_path: Path) -> None:
    repo, *_ = scan(tmp_path, {"XAIOS-1": ticket(comments=[comment(10, READY_G2, 15)])}, record=False)
    assert not (repo / ".tmp").exists()


def test_each_item_is_its_own_lead_miss(tmp_path: Path) -> None:
    t = {"XAIOS-1": ticket(comments=[comment(10, READY_G2, 15)]), "XAIOS-2": ticket(comments=[comment(11, f"[{WORKER_ID}] 請 lead reap", 20)])}
    repo, *_ = scan(tmp_path, t)
    assert sorted(e["data"]["kind"] for e in buffered_events(repo)) == ["ready_for_gate", "worker_request"]


def test_agents_come_from_config_not_from_the_source(tmp_path: Path) -> None:
    # a human with an unregistered id is not an AI account; a registered AI id is
    t = {"XAIOS-5": ticket("Blocked", ["human-input"], [comment(21, "answer", 30, AI_M1, "AI team1")])}
    _, _, _, code, out = scan(tmp_path, t)
    assert code == 0 and out["items"] == []
