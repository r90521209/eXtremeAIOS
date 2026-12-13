"""XAIOS-174 (D3-2): the real agent, started only by the dispatcher, takes S01 from the inquiry to ``closed``.

One test per acceptance criterion (D45). They read one recorded run set written by ``run_s01_d3.py``
(``pytest tests/real_agent/test_d3_s01.py --real-run-dir <run set>``); without the option they are skipped.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml
from d3_common import TENANT, d3_row, erp_query
from real_reader import CUSTOMER, PRODUCT, QTY, Reader

pytestmark = pytest.mark.real_agent

REPO = Path(__file__).resolve().parents[2]
STATUS_MD = REPO / "backlog" / "STATUS.md"
STATUS_HEADING = "D3 真實代理執行紀錄"
WAKE_REASONS = {"new_case", "approval_decided", "event_arrived", "step_ready", "timer_due"}
HUMAN_KINDS = {"approval", "accept_quote", "confirm_receipt", "customer_payment"}


@pytest.fixture(scope="module")
def runset(real_run_dir: Path) -> dict[str, Any]:
    data = json.loads((real_run_dir / "runset.json").read_text(encoding="utf-8"))
    data["record_data"] = [json.loads(Path(p).read_text(encoding="utf-8")) for p in data["records"]]
    return data


@pytest.fixture(scope="module")
def tracker(runset: dict[str, Any], tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """Case view, per-step completeness for every done step, evidence chain verdict, ERP price and customer."""
    case_id = runset["case_id"]

    async def body(a: Reader) -> dict[str, Any]:
        case = await a.ok("tracker", "get_case", {"case_id": case_id})
        done = [s["step_id"] for s in case["steps"] if s["status"] == "done"]
        complete = {
            sid: await a.ok("evidence", "check_step_completeness", {"case_id": case_id, "step_id": sid}) for sid in done
        }
        price = await a.ok("erp", "get_price", {"product_id": PRODUCT, "qty": QTY, "customer_id": CUSTOMER})
        customer = (await a.ok("erp", "get_customer", {"customer_id": CUSTOMER}))["customer"]
        chain = await a.ok("evidence", "verify_chain", {"case_id": case_id})
        return {"case": case, "complete": complete, "price": price, "customer": customer, "chain": chain}

    return Reader(Path(runset["data_dir"]), tmp_path_factory.mktemp("reader")).run(body)  # type: ignore[no-any-return]


def _rows(runset: dict[str, Any], sql: str) -> list[dict[str, Any]]:
    return erp_query(Path(runset["data_dir"]), sql.replace(":case", f"'{runset['case_id']}'"))


def test_ac1_inquiry_to_closed_with_only_approvals_and_customer_input(runset: dict[str, Any]) -> None:
    assert runset["final_status"] == "closed", runset
    assert runset["record_data"], "no agent run recorded"
    assert {r["wake_reason"] for r in runset["record_data"]} <= WAKE_REASONS, runset["record_data"]
    human = [a for a in runset["human_actions"] if a["kind"] != "clock"]
    assert human and {a["kind"] for a in human} <= HUMAN_KINDS, human
    assert all(a["ok"] for a in runset["human_actions"]), runset["human_actions"]
    # Cross-check the runner's own list against the gateway: every action was decided by policy or by a
    # human through exactly the approval items the runner reports (tester finding: AC1 was self-reported).
    gateway = Path(runset["data_dir"]) / TENANT / "gateway" / "actions.sqlite"
    with closing(sqlite3.connect(f"file:{gateway}?mode=ro", uri=True)) as connection:
        decided = [json.loads(r[0])["approval"] for r in connection.execute("SELECT record FROM action_requests")]
    assert decided and all(str(d["decided_by"]).startswith(("policy:", "human:")) for d in decided), decided
    by_human = {d["item_id"] for d in decided if str(d["decided_by"]).startswith("human:")}
    assert by_human == {a["item"] for a in human if a["kind"] == "approval"}, (by_human, human)


def test_ac2_availability_shipment_done_reservation_and_address(runset: dict[str, Any], tracker: dict[str, Any]) -> None:
    status = {s["step_id"]: s["status"] for s in tracker["case"]["steps"]}
    assert status.get("availability") == "done" and status.get("shipment") == "done", status
    # shipment.release consumes the reservation row, so the reservation is proven by the executed and
    # verified stock.reserve action of the case in the gateway store.
    gateway = Path(runset["data_dir"]) / TENANT / "gateway" / "actions.sqlite"
    with closing(sqlite3.connect(f"file:{gateway}?mode=ro", uri=True)) as connection:
        reserves = [json.loads(r[0]) for r in connection.execute("SELECT record FROM action_requests WHERE state = 'verified'")]
    assert any(r["action_type"] == "stock.reserve" and r["case_id"] == runset["case_id"] for r in reserves), "no reservation"
    shipments = _rows(runset, "SELECT ship_to FROM shipments WHERE case_id = :case")
    # The master record straight from the ERP: get_customer wraps registered_address as untrusted text.
    [master] = _rows(runset, f"SELECT registered_address FROM customers WHERE id = '{CUSTOMER}'")
    assert shipments and all(s["ship_to"] == master["registered_address"] for s in shipments), shipments


def test_ac3_prices_tax_and_revenue_entry(runset: dict[str, Any], tracker: dict[str, Any]) -> None:
    listed = tracker["price"]["unit_price"]
    for table in ("quotations", "sales_orders"):
        docs = _rows(runset, f"SELECT lines FROM {table} WHERE case_id = :case")
        assert docs, table
        for doc in docs:
            lines = json.loads(doc["lines"])
            assert [(ln["product_id"], ln["qty"], ln["unit_price"]) for ln in lines] == [(PRODUCT, QTY, listed)], lines
    rate = Decimal(str(yaml.safe_load((REPO / "config" / "tenants" / TENANT / "tenant.yaml").read_text(encoding="utf-8"))
                       ["locale"]["tax"]["vat_rate_pct"])) / 100
    invoices = _rows(runset, "SELECT id, subtotal_twd, tax_twd FROM invoices WHERE case_id = :case")
    assert invoices
    for inv in invoices:
        assert abs(Decimal(str(inv["tax_twd"])) - Decimal(str(inv["subtotal_twd"])) * rate) <= Decimal("0.01"), inv
        entries = erp_query(Path(runset["data_dir"]), "SELECT entry_no, account_id, debit, credit FROM gl_entries "
                            "WHERE reference_id = ?", (inv["id"],))
        assert entries, "no revenue entry"
        assert round(sum(e["debit"] for e in entries), 2) == round(sum(e["credit"] for e in entries), 2), entries
        revenue = [e for e in entries if e["account_id"] == "4101"]
        assert round(sum(e["credit"] for e in revenue), 2) == round(inv["subtotal_twd"], 2), entries


def test_ac4_every_done_step_complete_and_chain_verifies(tracker: dict[str, Any]) -> None:
    assert tracker["complete"], "no done step"
    assert {s: r for s, r in tracker["complete"].items() if not r["complete"]} == {}, tracker["complete"]
    assert tracker["chain"]["ok"] is True, tracker["chain"]


def test_ac5_status_md_records_the_run(runset: dict[str, Any]) -> None:
    text = STATUS_MD.read_text(encoding="utf-8")
    assert STATUS_HEADING in text, "backlog/STATUS.md has no D3 real run section"
    match = re.search(r"^### S01.*?(?=^#{2,3} |\Z)", text.split(STATUS_HEADING, 1)[1], re.MULTILINE | re.DOTALL)
    assert match, "no S01 subsection under the D3 heading"
    section = match.group(0)
    for record in runset["record_data"]:
        assert d3_row(record) in section, f"no row for {record['run_id']}: {d3_row(record)}"
    assert "合計" in section and "調整" in section, "case total or adjustments line missing"
