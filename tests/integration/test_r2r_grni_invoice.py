"""XAIOS-275: goods accrued at period end become inventory exactly once, through the purchasing process.

One test per acceptance criterion (D45). One module-scoped run through real MCP server subprocesses, a temporary data
directory, no fixed ports: 2026-10 is closed and locked with its accrual, during 2026-11 100 kg of M-CU-01 are bought
at the standard cost of 420 (receipt, inspection, invoice, three-way match, accounts payable), then 2026-11 is closed.
The price equals the standard cost because a price variance is not handled (XAIOS-277 A).
"""

from __future__ import annotations

import json
from contextlib import closing
from typing import Any

import pytest
from aios.adapters.erp.mock import db
from p2p_agent import P2pAgent
from r2r_agent import ENTITY, GRNI, R2R_JOURNALS, R2rAgent
from test_r2r_period_reversal import NEXT, _close_and_lock

pytestmark = pytest.mark.xdist_group("r2r_grni_invoice")

PRICE = "420"  # the standard cost of M-CU-01
QUOTES = {"S-3001": PRICE, "S-3002": "428", "S-3003": "435"}  # S-3001 wins
QTY = 100


def _buy(r2r: R2rAgent) -> str:
    """P2P to the posted payable on the data directory of the R2R agent; returns the delivery note."""
    a = P2pAgent.attach(r2r.data_root, r2r.tmp_path)
    a.trace_tools = True
    # The budget was committed at the last purchase price (415), so an order at 420 waits for the manager (policy).
    a.human_decides = lambda _action_type, approval_id: a.approve(approval_id, "human:proc.mgr")
    case_id = a.requisition_command()

    async def sourcing(a: P2pAgent) -> None:
        await a.requisition_and_budget(case_id, qty=QTY)
        await a.supplier_selection(case_id)
        await a.rfq_and_wait(case_id)

    a.run(sourcing)
    for supplier_id, price in QUOTES.items():
        a.supplier_quote_command(case_id, supplier_id, price)

    async def ordered(a: P2pAgent) -> str:
        await a.compare_and_award(case_id)
        return str((await a.purchase_order_and_wait(case_id))["po_id"])

    po_id = a.run(ordered)
    a.po_confirmation_command(case_id, po_id)

    async def awaiting_delivery(a: P2pAgent) -> None:
        await a.po_confirmed(case_id)
        await a.skip_contract(case_id)
        await a.wait_for_delivery(case_id)

    a.run(awaiting_delivery)
    a.goods_delivery_command(case_id, po_id)

    async def received(a: P2pAgent) -> tuple[str, str]:
        done = await a.goods_received(case_id)
        await a.wait_for_inspection(case_id)
        return done["note"]["id"], done["receipt_id"]

    note_id, receipt_id = a.run(received)
    a.inspection_result_command(case_id, receipt_id)

    async def inspected(a: P2pAgent) -> None:
        await a.inspection_recorded(case_id)
        await a.wait_for_invoice(case_id)

    a.run(inspected)
    a.supplier_invoice_command(case_id, po_id)

    async def payable(a: P2pAgent) -> None:
        await a.invoice_received(case_id)
        await a.three_way_match(case_id)
        await a.accounts_payable(case_id)

    a.run(payable)
    return note_id


def _name_delivery_note(a: R2rAgent, note_id: str) -> None:
    """Test setup, not an action: the seeded GRNI line of 2026-11 names the delivery note."""
    with a.in_context(), closing(db.connect_readwrite()) as connection, connection:
        where = "WHERE basis_type = ? AND period = ? AND entity_id = ?"
        key = (GRNI, NEXT, ENTITY)
        (text,) = connection.execute(f"SELECT lines FROM calculation_bases {where}", key).fetchone()
        (line,) = json.loads(text)
        connection.execute(f"UPDATE calculation_bases SET lines = ? {where}",
                           (json.dumps([{**line, "delivery_note_id": note_id}]), *key))


@pytest.fixture(scope="module")
def run(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """The case of 2026-11 with step 7 done and step 8 not started."""
    agent = R2rAgent(tmp_path_factory.mktemp("r2r_grni_invoice"))
    agent.trace_tools = True
    agent.reset_erp()
    agent.seed_period()
    october = agent.open_close_command()
    agent.run(lambda a: _close_and_lock(a, october))
    note_id = _buy(agent)
    agent.advance_clock(28)  # simulated clock starts 2026-11-16T09:00Z: now 2026-12-14
    agent.period = NEXT
    agent.seed_period()
    _name_delivery_note(agent, note_id)
    case_id = agent.open_close_command()

    async def to_step_8(a: R2rAgent) -> dict[str, Any]:
        (reversal,) = await a.journals(status="parked")
        run_id = (await a.source_transactions(case_id))["run_id"]
        await a.data_collection(case_id, run_id)
        await a.journal_preparation(case_id, run_id)
        validation = await a.accounting_rule_validation(case_id, run_id)
        subledgers = await a.subledger_processing(case_id, run_id)
        posting = await a.gl_posting(case_id, run_id, validation["report_id"])
        reconciliation = await a.account_reconciliation(case_id, run_id)
        return {"run_id": run_id, "reversal_id": reversal["id"], "subledgers": subledgers,
                "batch_id": posting["posted"]["executed"]["erp_refs"]["document_id"], "reconciliation": reconciliation}

    return {"agent": agent, "case_id": case_id, "note_id": note_id, **agent.run(to_step_8)}


def test_ac1_goods_with_a_posted_receipt_cannot_be_accrued(run: dict[str, Any]) -> None:
    agent, case_id = run["agent"], run["case_id"]

    async def simulate(a: R2rAgent) -> dict[str, Any]:
        step = await a.r2r_step(case_id, "accruals_adjustments", R2R_JOURNALS)
        basis = await a.ok("erp", "get_calculation_basis", {"basis_type": GRNI, "period": NEXT, "entity_id": ENTITY})
        assert [line["delivery_note_id"] for line in basis["lines"]] == [run["note_id"]]
        entries = (await a.ok("erp", "get_gl_entries", {}))["entries"]
        rationale = f"Accrue from {basis['basis_document_id']}."
        simulated = await a.write(
            "gateway", "simulate_action", R2R_JOURNALS, case_id=case_id, step_item_id=step["id"],
            action_type="adjusting_journal.post",
            payload={"close_run_id": run["run_id"], "entity_id": ENTITY, "adjustment_type": GRNI,
                     "basis_document_id": basis["basis_document_id"], "reconciliation_certificate_id": None,
                     "rationale": rationale})
        return {"simulated": simulated, "before": entries,
                "after": (await a.ok("erp", "get_gl_entries", {}))["entries"], "balances": await a.balances(NEXT)}

    done = agent.run(simulate)

    assert done["simulated"]["state"] == "rejected", done["simulated"]
    (failed,) = [r for r in done["simulated"]["invariant_results"] if not r["passed"]]
    assert failed["id"] == "amount_from_basis" and run["note_id"] in failed["detail"], failed
    assert "has a goods receipt booked" in failed["detail"], failed
    assert done["after"] == done["before"]
    assert done["balances"].get("1215", 0) == 0


def test_ac2_after_receipt_and_invoice_inventory_equals_its_subledger(run: dict[str, Any]) -> None:
    async def ledger(a: R2rAgent) -> dict[str, Any]:
        return {"entries": (await a.ok("erp", "get_gl_entries", {}))["entries"], "balances": await a.balances(NEXT),
                "posted": await a.journals(status="posted")}

    done = run["agent"].run(ledger)

    (reversal,) = [journal for journal in done["posted"] if journal["id"] == run["reversal_id"]]
    assert reversal["batch_id"] == run["batch_id"], reversal  # posted by the batch of the 2026-11 close
    summary = run["subledgers"]["summaries"]["inventory"]
    certificate = run["reconciliation"]["certificates"]["1210"]
    assert (done["balances"]["1210"], summary["total_twd"]) == (674000, 674000), summary  # 632,000 + 42,000
    assert certificate["unexplained_difference_twd"] == 0, certificate
    assert done["balances"].get("2179", 0) == 0
    accounts: dict[str, set[str]] = {}
    for entry in done["entries"]:
        accounts.setdefault(entry["entry_no"], set()).add(entry["account_id"])
    assert any("1215" in used for used in accounts.values())  # October's accrual and its reversal are in the ledger
    assert not [number for number, used in accounts.items() if {"1215", "1210"} <= used]
