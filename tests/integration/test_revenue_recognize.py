"""revenue.recognize (XAIOS-148, D2-6): revenue is posted ex VAT once, after shipment, invoice and receipt confirmation.
The journal also books the receivable including VAT and the output VAT (D81).

One test per acceptance criterion (D45). Real MCP server subprocesses, temporary data directories, no fixed ports.
The whole chain is real: 10,000 pcs at 10.5 is 105,000 net (invoice 110,250 with 5% VAT); the customer confirms receipt.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fake_agent import FakeAgent, tool

PRODUCT, QTY, PRICE = "P-CN-0401", 10000, 10.5
ADDRESS = "台北市內湖區瑞光路100號"
CONTROLLER = "human:controller"


def _recognised_case(tmp_path: Path) -> tuple[FakeAgent, str, dict[str, Any]]:
    agent = FakeAgent(tmp_path).for_customer("C-1001", QTY, "eom30")
    agent.reset_erp()
    case_id = agent.create_case("revenue recognize")

    async def prepare(a: FakeAgent) -> dict[str, Any]:
        order_id = await a.to_order(case_id, PRICE)
        credit = await a.credit_submit(case_id, order_id, "release", "Within the limit and nothing overdue.")
        assert (await a.credit_execute(credit["action_id"]))["state"] == "verified"
        await a.credit_done(case_id, credit, "release")
        lines = [{"product_id": PRODUCT, "qty": QTY}]
        assert (await a.reserve_stock(case_id, order_id, lines))["executed"]["state"] == "verified"
        shipped = await a.release_shipment(case_id, order_id, lines, ADDRESS, QTY)
        assert shipped["executed"]["state"] == "verified"
        a.advance_clock(26)  # simulated clock starts 2026-11-16T09:00Z: now 2026-12-12
        simulation = await a.invoice_simulate(case_id, order_id, {
            "order_id": order_id, "shipment_id": shipped["executed"]["erp_refs"]["document_id"]})
        assert (await a.invoice_issue(case_id, simulation, "human:fin.mgr"))["executed"]["state"] == "verified"
        [invoice] = await a.invoices_of(order_id)
        await a.invoiced_to_receivable(case_id, invoice)
        return {"invoice": invoice, "shipment_id": shipped["executed"]["erp_refs"]["document_id"]}

    ready = agent.run(prepare)
    done = tool(agent.env, "demo", "customer-input", "confirm-receipt", "--shipment", ready["shipment_id"],
                "--operator", "demo-operator", "--transaction-id", "T-RECEIPT-148")
    assert done.returncode == 0, done.stderr
    return agent, case_id, ready["invoice"]


def test_revenue_recognize_posts_balanced_ex_vat_entry(tmp_path: Path) -> None:
    agent, case_id, invoice = _recognised_case(tmp_path)
    payload = {"invoice_id": invoice["id"], "period": "2026-12"}

    async def recognise(a: FakeAgent) -> dict[str, Any]:
        simulation = await a.revenue_simulate(case_id, payload)
        assert simulation["simulated"]["state"] == "simulated", simulation
        assert float(simulation["simulated"]["derived"]["recognized_twd"]) == 105000.0
        assert simulation["simulated"]["derived"]["trigger_met"] is True
        return await a.revenue_execute(case_id, simulation, CONTROLLER)

    out = agent.run(recognise)
    assert out["executed"]["state"] == "verified", out
    rows = agent.gl_rows()
    assert len(rows) == 3 and len({r[0] for r in rows}) == 1
    assert sorted((r[2], r[3], r[4]) for r in rows) == [
        ("1191", 110250.0, 0.0), ("2204", 0.0, 5250.0), ("4101", 0.0, 105000.0)]
    assert {(r[1], r[5]) for r in rows} == {("2026-12", invoice["id"])}


def test_revenue_recognize_rejects_second_recognition(tmp_path: Path) -> None:
    agent, case_id, invoice = _recognised_case(tmp_path)
    payload = {"invoice_id": invoice["id"], "period": "2026-12"}

    async def twice(a: FakeAgent) -> dict[str, Any]:
        first = await a.revenue_simulate(case_id, payload)
        assert (await a.revenue_execute(case_id, first, CONTROLLER))["executed"]["state"] == "verified"
        return await a.revenue_simulate(case_id, payload, step=first["step"])

    again = agent.run(twice)["simulated"]
    assert again["state"] == "rejected", again
    failed = {r["id"] for r in again["invariant_results"] if not r["passed"]}
    assert failed == {"not_already_recognized"}
    assert len(agent.gl_rows()) == 3
