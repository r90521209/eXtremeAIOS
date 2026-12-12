"""invoice.issue (XAIOS-146, D2-4): the gateway computes the invoice amounts; finance_manager approves.

One test per acceptance criterion (D45). Real MCP server subprocesses, temporary data directories, no fixed ports.
The scenario ships 10,000 pcs at 10.5 (105,000 TWD, below the 200,000 contract skip threshold, so the case can
reach the shipment through the scripted agent without a contract): subtotal 105,000.00, tax 5,250.00, total 110,250.00.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

from fake_agent import FakeAgent

PRODUCT, QTY, PRICE = "P-CN-0401", 10000, 10.5
ADDRESS = "台北市內湖區瑞光路100號"
FIN_MANAGER = "human:fin.mgr"


def _scenario(tmp_path: Path, payload_extra: dict[str, Any], approve: bool) -> tuple[FakeAgent, dict[str, Any]]:
    tmp_path.mkdir(exist_ok=True)
    agent = FakeAgent(tmp_path).for_customer("C-1001", QTY, "eom30")
    agent.reset_erp()
    case_id = agent.create_case("invoice issue")

    async def script(a: FakeAgent) -> dict[str, Any]:
        order_id = await a.to_order(case_id, PRICE)
        credit = await a.credit_submit(case_id, order_id, "release", "Within the limit and nothing overdue.")
        assert (await a.credit_execute(credit["action_id"]))["state"] == "verified"
        await a.credit_done(case_id, credit, "release")
        lines = [{"product_id": PRODUCT, "qty": QTY}]
        assert (await a.reserve_stock(case_id, order_id, lines))["executed"]["state"] == "verified"
        shipped = await a.release_shipment(case_id, order_id, lines, ADDRESS, QTY)
        assert shipped["executed"]["state"] == "verified"
        shipment_id = shipped["executed"]["erp_refs"]["document_id"]
        a.advance_clock(26)  # simulated clock starts 2026-11-16T09:00Z: now 2026-12-12
        simulation = await a.invoice_simulate(case_id, order_id, {"order_id": order_id, "shipment_id": shipment_id, **payload_extra})
        out: dict[str, Any] = {"order_id": order_id, "shipment_id": shipment_id, "simulation": simulation}
        if approve and simulation["simulated"].get("state") == "simulated":
            out["issued"] = await a.invoice_issue(case_id, simulation, FIN_MANAGER)
        out["invoices"] = await a.invoices_of(order_id)
        return out

    return agent, agent.run(script)


def test_invoice_amounts_computed_by_gateway(tmp_path: Path) -> None:
    _, rejected = _scenario(tmp_path / "extra", {"amount_twd": 1.0}, approve=False)
    answer = rejected["simulation"]["simulated"]
    assert answer["error"]["code"] == "SCHEMA_VIOLATION"
    assert rejected["invoices"] == []

    _, computed = _scenario(tmp_path / "plain", {}, approve=False)
    derived = computed["simulation"]["simulated"]["derived"]
    assert (Decimal(str(derived["subtotal_twd"])), Decimal(str(derived["tax_twd"])), Decimal(str(derived["amount_twd"]))) == (
        Decimal("105000.00"), Decimal("5250.00"), Decimal("110250.00"))


def test_invoice_and_ar_item_with_due_date(tmp_path: Path) -> None:
    agent, out = _scenario(tmp_path, {}, approve=True)
    assert out["issued"]["approval"]["approver_role"] == "finance_manager"
    assert out["issued"]["executed"]["state"] == "verified"
    [invoice] = out["invoices"]
    assert (invoice["subtotal_twd"], invoice["tax_twd"], invoice["total_twd"]) == (105000.0, 5250.0, 110250.0)
    assert invoice["shipment_id"] == out["shipment_id"] and invoice["due_date"] == "2027-01-30"
    [item] = agent.ar_items_of(invoice["id"])
    assert (item["original_twd"], item["open_twd"]) == (110250.0, 110250.0)
