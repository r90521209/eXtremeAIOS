"""XAIOS-364 (RB-1): the real agent, started only by the dispatcher, takes R2R scenario R02 to a locked period.

One test per acceptance criterion (D45). They read one recorded run set written by ``run_r02_rb.py``
(``pytest tests/real_agent/test_rb_r02.py --real-run-dir <run set>``); without the option they are skipped. The
expected values are those of the specification; none is derived from the data that is checked.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from d3_common import TENANT, erp_query
from pb_checks import action_requests, assert_status_section, load_runset
from real_reader import Reader

pytestmark = pytest.mark.real_agent

STATUS_HEADING = "R-B 真實代理執行紀錄"
PERIOD, NEXT_PERIOD, ENTITY = "2026-10", "2026-11", "E-TW01"
REVENUE_TWD, ACCRUAL_TWD = 105000, 41000
GRNI = "goods_received_not_invoiced"
WAKE_REASONS = {"new_case", "step_ready", "lease_expired", "approval_decided", "event_arrived", "timer_due"}
# The five approvals a person decides, and who.
APPROVALS = {
    "adjusting_journal.post": "controller",
    "disclosure_package.prepare": "controller",
    "financial_statements.sign_off": "controller",
    "financial_report.publish": "cfo",
    "period.lock": "controller",
}
SKIPPED = {"intercompany_reconciliation", "consolidation"}
# "In Traditional Chinese" as the D4 acceptance test judges it (tests/integration/test_demo_reset.py).
CHINESE = re.compile(r"[一-鿿]")
ENGLISH_SENTENCE = re.compile(r"(?:\b[A-Za-z]{2,}\b[ ,]+){3}\b[A-Za-z]{2,}\b")  # four English words in a row


@pytest.fixture(scope="module")
def runset(real_run_dir: Path) -> dict[str, Any]:
    return load_runset(real_run_dir)


def _read(runset: dict[str, Any], tmp_path: Path, body: Any) -> Any:
    return Reader(Path(runset["data_dir"]), tmp_path).run(body)


def _case(runset: dict[str, Any], tmp_path: Path) -> dict[str, Any]:
    async def body(a: Reader) -> dict[str, Any]:
        return await a.ok("tracker", "get_case", {"case_id": runset["case_id"]})  # type: ignore[no-any-return]

    return _read(runset, tmp_path, body)  # type: ignore[no-any-return]


def _items(runset: dict[str, Any], tmp_path: Path, **filters: Any) -> list[dict[str, Any]]:
    """Tracker items of the run set, each with its comments."""
    from aios.adapters.tracker.local import LocalTrackerAdapter

    with Reader(Path(runset["data_dir"]), tmp_path).in_context():
        tracker = LocalTrackerAdapter()
        return [{**item, "comments": tracker.get_comments(item["id"])} for item in tracker.search(**filters)]


def test_ac1_only_the_request_and_five_approvals_by_the_right_roles(runset: dict[str, Any], tmp_path: Path) -> None:
    assert _case(runset, tmp_path)["case"]["status"] == runset["final_status"] == "closed", runset["stop"]
    records = runset["record_data"]
    assert records and all(r["run_id"].startswith("d3-") for r in records), records  # the dispatcher's run ids
    assert {r["wake_reason"] for r in records} <= WAKE_REASONS, records
    log = [json.loads(x) for x in Path(runset["dispatcher_log"]).read_text(encoding="utf-8").splitlines()]
    woken = [x["reason"] for x in log if x["woken"]]
    assert sorted(woken) == sorted(r["wake_reason"] for r in records), (woken, records)
    human = [a for a in runset["human_actions"] if a["kind"] != "clock"]
    assert [a["kind"] for a in human] == ["open_close"] + ["approval"] * len(APPROVALS), human
    assert all(a["ok"] for a in human), human
    # True only in manual mode (XAIOS-367); a run set recorded before has no ``wait_for_human``.
    assert runset["real_person_decided"] is runset.get("wait_for_human", False), human
    # The gateway store, not the runner's own list, says which actions a human decided.
    by_human = [a for a in action_requests(runset)
                if str((a.get("approval") or {}).get("decided_by")).startswith("human:")]  # fmt: skip
    assert sorted((a["action_type"], a["approval"]["decided_by"]) for a in by_human) == sorted(
        (action, f"human:{role}") for action, role in APPROVALS.items()
    ), by_human
    items = _items(runset, tmp_path, type="approval")
    assert {i["id"] for i in items} == {a["item"] for a in human[1:]} and len(items) == len(APPROVALS), items
    assert [i["status"] for i in items] == ["approved"] * len(APPROVALS), items
    assert _items(runset, tmp_path, type="exception") == []  # resolving one would be another human input
    assert [c["id"] for c in _items(runset, tmp_path, type="case")] == [runset["case_id"]]
    # No other input in the stored data: agents wrote every comment, and no evidence comes from a person or
    # from a run the dispatcher did not record.
    assert [c for i in _items(runset, tmp_path) for c in i["comments"]
            if not c["author"].startswith(("r2r-", "assurance-"))] == []  # fmt: skip
    evidence = Path(runset["data_dir"]) / TENANT / "evidence" / f"{runset['case_id']}.jsonl"
    rows = [json.loads(x) for x in evidence.read_text(encoding="utf-8").splitlines()]
    assert {r["actor"]["type"] for r in rows} <= {"agent", "service"}
    assert {r["run_id"] for r in rows} == {r["run_id"] for r in records}


def test_ac2_closed_and_locked_with_the_expected_figures(runset: dict[str, Any], tmp_path: Path) -> None:
    async def body(a: Reader) -> dict[str, Any]:
        reports = await a.ok("erp", "search_documents", {"doc_type": "financial_report", "filters": {}})
        [report] = [r for r in reports["documents"] if r["status"] == "published"]
        version = await a.ok("erp", "get_financial_statements", {"version_id": report["statements_version_id"]})
        return {
            "case": await a.ok("tracker", "get_case", {"case_id": runset["case_id"]}),
            "period": await a.ok("erp", "get_period", {"period": PERIOD, "entity_id": ENTITY}),
            "statements": version["statements"],
            "trial": await a.ok("erp", "get_trial_balance", {"period": PERIOD, "entity_id": ENTITY}),
            "journals": (await a.ok("erp", "search_journals", {"period": PERIOD}))["journals"],
            "next": (await a.ok("erp", "search_journals", {"period": NEXT_PERIOD}))["journals"],
        }

    seen = _read(runset, tmp_path, body)
    assert seen["case"]["case"]["status"] == "closed", seen["case"]["case"]
    assert seen["period"]["periods"][0]["status"] == "locked", seen["period"]
    steps = {s["step_id"]: (s["status"], s["outcome"]) for s in seen["case"]["steps"]}
    assert {s: steps[s] for s in SKIPPED} == dict.fromkeys(SKIPPED, ("cancelled", "skipped")), steps
    data = Path(runset["data_dir"])
    assert not [a for a in action_requests(runset) if a["action_type"] in ("intercompany.certify", "consolidation.run")]
    [accrual] = [j for j in seen["journals"] if j["adjustment_type"] == GRNI]
    assert (accrual["status"], accrual["amount_twd"]) == ("posted", ACCRUAL_TWD), accrual
    assert str(accrual["auto_reversal_date"]).startswith(NEXT_PERIOD), accrual
    [reversal] = [j for j in seen["next"] if j["reverses_journal_id"] == accrual["id"]]
    assert reversal["amount_twd"] == ACCRUAL_TWD, reversal
    assert seen["trial"]["balanced"] is True, seen["trial"]
    [totals] = erp_query(data, "SELECT ROUND(SUM(debit), 2) AS debit, ROUND(SUM(credit), 2) AS credit FROM gl_entries")
    assert totals["debit"] == totals["credit"] > 0, totals
    revenue = [x["value"] for x in seen["statements"]["income_statement"] if x["line"] == "revenue"]
    assert revenue == [REVENUE_TWD], seen["statements"]["income_statement"]


def test_ac3_approval_before_publication_and_lock_and_reasons_in_chinese(
    runset: dict[str, Any], tmp_path: Path
) -> None:
    async def body(a: Reader) -> list[dict[str, Any]]:
        return (await a.evidence(runset["case_id"]))[0]  # type: ignore[no-any-return]

    records = _read(runset, tmp_path, body)
    requests = action_requests(runset)
    for action_type, role in (("financial_report.publish", "cfo"), ("period.lock", "controller")):
        ids = {a["action_id"] for a in requests if a["action_type"] == action_type}
        executed_at, execution = next((i, r) for i, r in enumerate(records)
                                      if r["kind"] == "execution" and r.get("action_id") in ids)  # fmt: skip
        approved_at, approval = next((i, r) for i, r in enumerate(records)
                                     if r["kind"] == "approval" and r.get("action_id") == execution["action_id"])  # fmt: skip
        data = approval["data"]["untrusted"]  # get_case_evidence wraps record data
        assert (data["decision"], data["decider_role"]) == ("approved", role), data
        assert str(data["decided_by"]).startswith("human:") and approved_at < executed_at, (approved_at, executed_at)

    approvals = _items(runset, tmp_path, type="approval")
    assert len(approvals) == len(APPROVALS), approvals
    # The agent's reason is the quoted block of the approval item; the rest of the item is written by the gateway.
    written = [(i["id"], "\n".join(x[2:] for x in i["summary_md"].splitlines() if x.startswith("> ")))
               for i in approvals]  # fmt: skip
    notes = [(s["step_id"], c["body"]) for s in _items(runset, tmp_path, type="step") for c in s["comments"]
             if c["author"].startswith(("r2r-", "assurance-"))]  # fmt: skip
    assert notes, "no step note written by an agent"
    wrong = [(where, text) for where, text in written + notes
             if not CHINESE.search(text) or ENGLISH_SENTENCE.search(text)]  # fmt: skip
    assert not wrong, wrong


def test_ac4_every_done_step_complete_and_chain_verifies(runset: dict[str, Any], tmp_path: Path) -> None:
    async def body(a: Reader) -> dict[str, Any]:
        case_id = runset["case_id"]
        chain = await a.ok("evidence", "verify_chain", {"case_id": case_id})
        assert chain["ok"] is True, chain
        case = await a.ok("tracker", "get_case", {"case_id": case_id})
        return {
            s["step_id"]: await a.ok("evidence", "check_step_completeness",
                                     {"case_id": case_id, "step_id": s["step_id"]})
            for s in case["steps"] if s["status"] == "done"
        }

    assert (Path(runset["data_dir"]) / TENANT / "evidence" / f"{runset['case_id']}.jsonl").is_file()
    complete = _read(runset, tmp_path, body)
    assert complete, "no done step"
    assert {s: r for s, r in complete.items() if not r["complete"]} == {}, complete


def test_ac5_status_md_records_the_runs(runset: dict[str, Any]) -> None:
    assert runset["record_data"], "no agent run recorded"
    assert_status_section(runset, "R02", heading=STATUS_HEADING)
