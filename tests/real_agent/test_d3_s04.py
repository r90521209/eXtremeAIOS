"""XAIOS-175 (D3-3): the real agent, started by the dispatcher, takes S04 (credit approval) to the shipment step.

One test per acceptance criterion (D45). They read one recorded run set written by ``run_s04_d3.py``
(``pytest tests/real_agent/test_d3_s04.py --real-run-dir <run set>``); without the option they are skipped.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from d3_common import d3_row, erp_query
from real_reader import Reader

pytestmark = pytest.mark.real_agent

REPO = Path(__file__).resolve().parents[2]
STATUS_MD = REPO / "backlog" / "STATUS.md"
STATUS_HEADING = "D3 真實代理執行紀錄"
CUSTOMER = "C-1002"
NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")


@pytest.fixture(scope="module")
def runset(real_run_dir: Path) -> dict[str, Any]:
    data = json.loads((real_run_dir / "runset.json").read_text(encoding="utf-8"))
    data["record_data"] = [json.loads(Path(p).read_text(encoding="utf-8")) for p in data["records"]]
    log = Path(data["dispatcher_log"])
    data["log"] = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if x.strip()]
    return data


@pytest.fixture(scope="module")
def state(runset: dict[str, Any], tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    case_id = runset["case_id"]

    async def body(a: Reader) -> dict[str, Any]:
        case = await a.ok("tracker", "get_case", {"case_id": case_id})
        credit = await a.ok("erp", "get_credit_status", {"customer_id": CUSTOMER})
        records, chain = await a.evidence(case_id)
        return {"case": case, "credit": credit, "records": records, "chain": chain}

    return Reader(Path(runset["data_dir"]), tmp_path_factory.mktemp("reader")).run(body)  # type: ignore[no-any-return]


def test_ac1_before_approval_credit_waits_and_nothing_shipped(runset: dict[str, Any]) -> None:
    snap = runset["snapshot_before_credit_approval"]
    assert snap, "no snapshot: the credit manager never approved a credit.decide item"
    assert snap["approval_item"] == runset["credit_approval_item"]
    assert snap["credit_check_status"] == "awaiting_approval", snap
    assert snap["action_type"] == "credit.decide" and snap["credit_decide_state"] == "pending_approval", snap
    assert snap["shipments"] == [], snap


def test_ac2_approval_wakes_agent_and_shipment_done(runset: dict[str, Any], state: dict[str, Any]) -> None:
    snap = runset["snapshot_before_credit_approval"]
    ids = [r["run_id"] for r in runset["record_data"]]
    assert snap["last_run_id"] in ids, (snap, ids)
    after = runset["record_data"][ids.index(snap["last_run_id"]) + 1 :]
    assert after, "no agent run after the credit approval"
    assert after[0]["wake_reason"] == "approval_decided", after[0]
    woken = [e for e in runset["log"] if e["case_id"] == runset["case_id"] and e["woken"] and e["reason"] == "approval_decided"]
    assert woken, "dispatcher log has no approval_decided wake for the case"
    assert {s["step_id"]: s["status"] for s in state["case"]["steps"]}.get("shipment") == "done", state["case"]["steps"]
    shipments = erp_query(Path(runset["data_dir"]), "SELECT id FROM shipments WHERE case_id = ?", (runset["case_id"],))
    assert shipments, "no shipment row in the ERP"


def _numbers(text: str) -> set[Decimal]:
    return {Decimal(m.group(0).replace(",", "").rstrip(".")) for m in NUMBER.finditer(text)}


def test_ac3_credit_manager_approval_evidence_and_decision_figures(runset: dict[str, Any], state: dict[str, Any]) -> None:
    def data(record: dict[str, Any]) -> dict[str, Any]:  # the evidence server wraps record data as untrusted text
        raw = record.get("data") or {}
        return raw.get("untrusted", raw) if isinstance(raw, dict) else {}

    approvals = [data(r) for r in state["records"] if r["kind"] == "approval" and data(r).get("action_type") == "credit.decide"]
    assert approvals, "no approval record for credit.decide"
    assert any(
        a.get("decision") == "approved" and (a.get("decider_role") or a.get("decided_by_role")) == "credit_manager"
        for a in approvals
    ), approvals
    decisions = [r for r in state["records"] if r["kind"] == "decision" and r.get("step_id") == "credit_check"]
    assert decisions, "no decision record for credit_check"
    text = " ".join(f"{d['summary']} {json.dumps(d.get('data'), ensure_ascii=False)}" for d in decisions)
    found = _numbers(text)
    credit = state["credit"]
    limit, open_, overdue = (Decimal(str(credit[k])) for k in ("limit_twd", "open_twd", "overdue_twd"))
    orders = erp_query(Path(runset["data_dir"]), "SELECT lines FROM sales_orders WHERE case_id = ?", (runset["case_id"],))
    assert orders, "no sales order"
    subtotal = sum(Decimal(str(ln["qty"])) * Decimal(str(ln["unit_price"])) for ln in json.loads(orders[0]["lines"]))
    # the order amount may be stated with or without the 5 percent VAT
    exposures = {open_ + subtotal, open_ + subtotal * Decimal("1.05")}
    assert limit in found and open_ in found and overdue in found, (limit, open_, overdue, found)
    assert found & exposures, (exposures, found)


def test_ac4_status_md_s04_section(runset: dict[str, Any]) -> None:
    text = STATUS_MD.read_text(encoding="utf-8")
    assert STATUS_HEADING in text, "backlog/STATUS.md has no D3 real run section"
    match = re.search(r"^### S04.*?(?=^#{2,3} |\Z)", text.split(STATUS_HEADING, 1)[1], re.MULTILINE | re.DOTALL)
    assert match, "no S04 subsection under the D3 heading"
    section = match.group(0)
    assert runset["record_data"], "no agent run recorded"
    for record in runset["record_data"]:
        assert d3_row(record) in section, f"no row for {record['run_id']}: {d3_row(record)}"
    assert "合計" in section, "case total missing"
