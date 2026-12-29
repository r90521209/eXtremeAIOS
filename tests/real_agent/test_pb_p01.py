"""XAIOS-195 (PB-1): the real agent, started only by the dispatcher, takes P2P scenario P01 to ``closed``.

One test per acceptance criterion (D45). They read one recorded run set written by ``run_p01_pb.py``
(``pytest tests/real_agent/test_pb_p01.py --real-run-dir <run set>``); without the option they are skipped.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from d3_common import TENANT, d3_row, erp_query
from real_reader import Reader

pytestmark = pytest.mark.real_agent

REPO = Path(__file__).resolve().parents[2]
STATUS_MD = REPO / "backlog" / "STATUS.md"
STATUS_HEADING = "P-B 真實代理執行紀錄"
WAKE_REASONS = {"new_case", "step_ready", "lease_expired", "approval_decided", "event_arrived", "timer_due"}
HUMAN_KINDS = {"supplier_quote", "po_confirmation", "goods_delivery", "inspection_result", "supplier_invoice",
               "approval", "payment_confirmation"}  # fmt: skip
PAYMENT_ACTION = "supplier_payment.authorize"


@pytest.fixture(scope="module")
def runset(real_run_dir: Path) -> dict[str, Any]:
    data = json.loads((real_run_dir / "runset.json").read_text(encoding="utf-8"))
    data["record_data"] = [json.loads(Path(p).read_text(encoding="utf-8")) for p in data["records"]]
    return data


@pytest.fixture(scope="module")
def case_state(runset: dict[str, Any], tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Case view, per-step completeness of every done step, evidence records and chain verdict."""
    case_id = runset["case_id"]

    async def body(a: Reader) -> dict[str, Any]:
        case = await a.ok("tracker", "get_case", {"case_id": case_id})
        complete = {
            s["step_id"]: await a.ok("evidence", "check_step_completeness", {"case_id": case_id, "step_id": s["step_id"]})
            for s in case["steps"] if s["status"] == "done"
        }
        records, chain = await a.evidence(case_id)
        return {"case": case, "complete": complete, "records": records, "chain": chain}

    return Reader(Path(runset["data_dir"]), tmp_path_factory.mktemp("reader")).run(body)  # type: ignore[no-any-return]


def _rows(runset: dict[str, Any], sql: str, *params: Any) -> list[dict[str, Any]]:
    return erp_query(Path(runset["data_dir"]), sql, params or (runset["case_id"],))


def _actions(runset: dict[str, Any]) -> list[dict[str, Any]]:
    """Every action request of the gateway store of the run set."""
    gateway = Path(runset["data_dir"]) / TENANT / "gateway" / "actions.sqlite"
    with closing(sqlite3.connect(f"{gateway.as_uri()}?mode=ro", uri=True)) as connection:
        rows = connection.execute("SELECT action_id, state, record FROM action_requests").fetchall()
    return [{**json.loads(record), "action_id": action_id, "state": state} for action_id, state, record in rows]


def test_ac1_requisition_to_closed_with_only_supplier_bank_inputs_and_payment_approval(
    runset: dict[str, Any], case_state: dict[str, Any]
) -> None:
    # The tracker, not only the runner's own record, says the case is closed.
    assert case_state["case"]["case"]["status"] == runset["final_status"] == "closed", runset["stop"]
    records = runset["record_data"]
    assert records and all(r["run_id"].startswith("d3-") for r in records), records  # the dispatcher's run ids
    assert {r["wake_reason"] for r in records} <= WAKE_REASONS, records
    log = [json.loads(x) for x in Path(runset["dispatcher_log"]).read_text(encoding="utf-8").splitlines()]
    woken = [x["reason"] for x in log if x["woken"]]
    assert sorted(woken) == sorted(r["wake_reason"] for r in records), (woken, records)
    human = [a for a in runset["human_actions"] if a["kind"] != "clock"]
    assert human and {a["kind"] for a in human} <= HUMAN_KINDS, human
    assert all(a["ok"] for a in runset["human_actions"]), runset["human_actions"]
    # The gateway store, not the runner's own list, says which actions a human decided.
    by_human = [a for a in _actions(runset) if str((a.get("approval") or {}).get("decided_by")).startswith("human:")]
    assert [a["action_type"] for a in by_human] == [PAYMENT_ACTION], by_human
    assert [a["approval"]["item_id"] for a in by_human] == [a["item"] for a in human if a["kind"] == "approval"], human


def test_ac2_order_to_cheapest_supplier_paid_in_full_and_books_balance(runset: dict[str, Any]) -> None:
    totals = {
        q["supplier_id"]: sum(Decimal(str(ln["qty"])) * Decimal(str(ln["unit_price"])) for ln in json.loads(q["lines"]))
        for q in _rows(runset, "SELECT supplier_id, lines FROM supplier_quotes WHERE case_id = ?")
    }
    [order] = _rows(runset, "SELECT supplier_id FROM purchase_orders WHERE case_id = ? AND status != 'cancelled'")
    assert len(totals) == 3 and order["supplier_id"] == "S-3001" == min(totals, key=totals.__getitem__), totals
    [payment] = _rows(runset, "SELECT amount_twd FROM bank_payments WHERE case_id = ?")
    [invoice] = _rows(runset, "SELECT total_twd FROM supplier_invoices WHERE case_id = ?")
    assert payment["amount_twd"] == invoice["total_twd"], (payment, invoice)
    assert [i["open_twd"] for i in _rows(runset, "SELECT open_twd FROM ap_items WHERE case_id = ?")] == [0]
    entries = _rows(runset, "SELECT entry_no, account_id, debit, credit FROM gl_entries WHERE case_id = ?")
    assert entries and round(sum(e["debit"] for e in entries), 2) == round(sum(e["credit"] for e in entries), 2), entries


def test_ac3_finance_manager_approved_before_payment_to_the_master_account(
    runset: dict[str, Any], case_state: dict[str, Any]
) -> None:
    actions = {a["action_type"]: a["action_id"] for a in _actions(runset) if a["state"] == "verified"}
    records = case_state["records"]

    def first(kind: str, action_type: str) -> tuple[int, dict[str, Any]]:
        return next((i, r) for i, r in enumerate(records)
                    if r["kind"] == kind and r.get("action_id") == actions[action_type])  # fmt: skip

    approved_at, approval = first("approval", PAYMENT_ACTION)
    executed_at, execution = first("execution", "supplier_payment.execute")
    data = approval["data"]["untrusted"]  # get_case_evidence wraps record data
    assert data["decision"] == "approved" and data["decider_role"] == "finance_manager", data
    assert str(data["decided_by"]).startswith("human:"), data
    assert approved_at < executed_at, (approved_at, executed_at)
    assert datetime.fromisoformat(data["decided_at"]) <= datetime.fromisoformat(execution["ts"]), (data, execution["ts"])
    [paid] = _rows(runset, "SELECT p.bank_account, s.bank_account AS master FROM bank_payments p "
                   "JOIN payment_proposals q ON q.id = p.proposal_id JOIN suppliers s ON s.id = q.supplier_id "
                   "WHERE p.case_id = ?")  # fmt: skip
    assert paid["bank_account"] == paid["master"], paid


def test_ac4_every_done_step_complete_and_chain_verifies(case_state: dict[str, Any]) -> None:
    assert {s["status"] for s in case_state["case"]["steps"]} <= {"done", "cancelled"}, case_state["case"]["steps"]
    assert case_state["complete"], "no done step"
    assert {s: r for s, r in case_state["complete"].items() if not r["complete"]} == {}, case_state["complete"]
    assert case_state["chain"]["ok"] is True, case_state["chain"]


def test_ac5_status_md_records_the_run(runset: dict[str, Any]) -> None:
    text = STATUS_MD.read_text(encoding="utf-8")
    assert STATUS_HEADING in text, "backlog/STATUS.md has no P-B real run section"
    match = re.search(r"^### P01.*?(?=^#{2,3} |\Z)", text.split(STATUS_HEADING, 1)[1], re.MULTILINE | re.DOTALL)
    assert match, "no P01 subsection under the P-B heading"
    section = match.group(0)
    records = runset["record_data"]
    for record in records:
        assert d3_row(record) in section, f"no row for {record['run_id']}: {d3_row(record)}"
    turns = sum(r["num_turns"] or 0 for r in records)
    cost = sum(r["total_cost_usd"] for r in records)
    total = f"{len(records)} 次執行，{turns} 回合，US${cost:.2f}"
    assert any("合計" in line and total in line and "秒" in line for line in section.splitlines()), f"no total: {total}"
    assert "調整" in section.split("合計", 1)[1], "no adjustments line after the total"
