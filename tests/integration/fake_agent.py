"""Scripted, well-behaved fake agent for the tests (XAIOS-67, T08-1).

The MCP helpers moved to ``aios.console.mcp_agent`` (XAIOS-316) so that the demo script runner can use them; this
module re-exports them and adds what only a test may do: decide approvals (``approve``, ``inject_decision``), take
database snapshots and run the whole-case scenarios that decide approvals themselves.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from typing import Any

from aios.common import clock
from aios.console.mcp_agent import (  # noqa: F401  (re-exported for the tests)
    ACCOUNTING,
    BILLING,
    BOSS,
    CASH,
    CREDIT,
    CUSTOMER,
    FULFILL,
    PRODUCT,
    QTY,
    REPO,
    RUN_ID,
    SALES,
    SERVERS,
    SESSION_TIMEOUT,
    TENANT,
    TERMS,
    McpAgent,
    quote_payload,
    server_env,
    tool,
)


@dataclass
class Run:
    """What one scripted case run observed."""

    case_id: str
    notes: dict[str, Any] = field(default_factory=dict)


class FakeAgent(McpAgent):
    """The MCP helpers plus the approvals only a test decides."""

    def inject_decision(self, approval_id: str, decider: str) -> None:
        """Model an agent that wrote the tracker store itself: an approved decision by ``decider`` (any id)."""
        from aios.adapters.tracker.local import LocalTrackerAdapter

        with self.in_context():
            adapter = LocalTrackerAdapter()
            item = adapter.get(approval_id)
            adapter.transition(approval_id, "approved", item["version"], {
                "decided_by": decider, "decided_at": clock.now().isoformat(timespec="microseconds"),
                "decision_note": "injected into the store"})

    def approve(self, approval_id: str, decider: str = "human:sales.mgr") -> None:
        done = tool(self.env, "approve", approval_id, "--as", decider, "--decision", "approved",
                    "--note", "approved by the sales manager")
        assert done.returncode == 0, done.stderr

    def snapshot(self) -> dict[str, list[str]]:
        """Every row of the ERP, tracker and gateway action databases, read-only and sorted (setup, not an action)."""
        base = self.data_root / TENANT
        files = {"erp": base / "erp.sqlite", "tracker": base / "tracker.sqlite", "gateway": base / "gateway" / "actions.sqlite"}
        dump: dict[str, list[str]] = {}
        for label, path in files.items():
            with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as con:
                tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
                for table in tables:
                    rows = con.execute(f'SELECT * FROM "{table}"').fetchall()
                    dump[f"{label}.{table}"] = sorted(repr(row) for row in rows)
        return dump

    async def invoice_issue(self, case_id: str, simulation: dict[str, Any], decider: str) -> dict[str, Any]:
        """submit, approval by ``decider``, resume and execute of a simulated invoice.issue."""
        approval = await self.invoice_submit(case_id, simulation)
        self.approve(approval["id"], decider)
        return {"approval": approval, "executed": await self.invoice_resume(case_id, simulation)}

    async def revenue_execute(self, case_id: str, simulation: dict[str, Any], decider: str) -> dict[str, Any]:
        """submit, approval by ``decider``, resume and execute of a simulated revenue.recognize."""
        approval = await self.accounting_submit(case_id, simulation)
        self.approve(approval["id"], decider)
        return {"approval": approval, "executed": await self.accounting_resume(case_id, simulation)}

    async def report_execute(self, case_id: str, simulation: dict[str, Any], decider: str) -> dict[str, Any]:
        """submit, approval by ``decider``, resume and execute of a simulated report.publish."""
        return await self.revenue_execute(case_id, simulation, decider)

    # --- invoice, bank receipt and payment (XAIOS-147) ------------------------------------------

    def seed_invoice(self, order_id: str, shipment_id: str, case_id: str, total_twd: float = 220500.0) -> dict[str, str]:
        """Write an invoice and its AR item (original and open amount equal) straight into the ERP database.

        Test setup, not an action: the real invoice.issue path cannot reach 220,500.00 without a contract step.
        """
        invoice_id, number = "INV-T1", "AA-12345678"
        tax = round(total_twd / 21, 2)
        database = self.data_root / TENANT / "erp.sqlite"
        with closing(sqlite3.connect(database)) as con:
            con.execute("PRAGMA foreign_keys = ON")
            con.execute(
                "INSERT INTO invoices (id, invoice_no, order_id, shipment_id, case_id, subtotal_twd, tax_twd, total_twd, "
                "due_date, status, issued_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '2027-01-31', 'issued', '2026-12-12T00:00:00Z')",
                (invoice_id, number, order_id, shipment_id, case_id, total_twd - tax, tax, total_twd),
            )
            con.execute("INSERT INTO ar_items (id, invoice_id, original_twd, open_twd) VALUES ('AR-T1', ?, ?, ?)",
                        (invoice_id, total_twd, total_twd))
            con.commit()
        return {"invoice_id": invoice_id, "invoice_no": number}

    async def to_invoiced_order(self, case_id: str, qty: int = 20000) -> tuple[str, str]:
        """Order to released shipment; then the invoice is seeded (see seed_invoice). Returns the invoice id and number."""
        order_id = await self.to_order(case_id, 10.0)
        credit = await self.credit_submit(case_id, order_id, "release", "Within the limit and nothing overdue.")
        assert (await self.credit_execute(credit["action_id"]))["state"] == "verified"
        await self.credit_done(case_id, credit, "release")
        lines = [{"product_id": PRODUCT, "qty": qty}]
        assert (await self.reserve_stock(case_id, order_id, lines))["executed"]["state"] == "verified"
        shipped = await self.release_shipment(case_id, order_id, lines, "台北市內湖區瑞光路100號", qty)
        assert shipped["executed"]["state"] == "verified", shipped
        shipment = (await self.shipments_of(order_id))[0]
        seeded = self.seed_invoice(order_id, shipment["id"], case_id)
        return seeded["invoice_id"], seeded["invoice_no"]

    async def to_receivable(self, case_id: str, invoice_no: str) -> dict[str, Any]:
        """Close the shipment and invoice steps (no action: the invoice was seeded), then open receivable and wait."""
        shipment = await self.step_of(case_id, "shipment")
        await self.patch_facts(case_id, {"shipment": {"id": "SH-T1", "released_at": "2026-12-12T00:00:00Z",
                                                      "delivered_at": "2026-12-12T00:00:00Z"}})
        await self.write("tracker", "transition_item", FULFILL, item_id=shipment["id"], to_status="done",
                         expected_version=shipment["version"], note="shipment released and delivered")
        invoice = (await self.write("tracker", "claim_item", BILLING, item_id=(await self.open_step(case_id, "invoice"))["id"],
                                    lease_minutes=20))["item"]
        await self.patch_facts(case_id, {"invoice": {"id": "INV-T1", "number": invoice_no, "amount_twd": 220500.0,
                                                     "tax_twd": 10500.0, "due_date": "2027-01-31"}})
        await self.write("tracker", "transition_item", BILLING, item_id=invoice["id"], to_status="done",
                         expected_version=invoice["version"], note="invoice issued")
        step = (await self.write("tracker", "claim_item", BILLING, item_id=(await self.open_step(case_id, "receivable"))["id"],
                                 lease_minutes=20))["item"]
        current = await self.step_of(case_id, "receivable")
        await self.write("tracker", "transition_item", BILLING, item_id=step["id"], to_status="waiting",
                         expected_version=current["version"], note="waiting for the customer's payment",
                         wake_on=["bank.receipt"])
        return {**step, "case_id": case_id}

    async def main_case(self, case_id: str) -> Run:
        """Inquiry to sales order for a quote at 10.2 (15 percent off, sales manager approves)."""
        run = Run(case_id)
        await self.inquiry(case_id)
        step, simulated, submitted = await self.submit_quote(case_id, 10.2)
        action_id = simulated["action_id"]
        quote_step = await self.step_of(case_id, "quote")
        approval = await self.approval_of(case_id)
        early = await self.execute(action_id)  # the agent does not wait, but the gateway must not write
        run.notes["pending"] = {"simulated": simulated, "submitted": submitted, "step_status": quote_step["status"],
                                "approver_role": approval["approver_role"], "early": early,
                                "quotations_before": await self.quotations(case_id)}
        self.approve(approval["id"])
        executed = await self.resume_and_execute(step, action_id)
        assert executed.get("state") == "verified", executed
        quotation_id = executed["erp_refs"]["document_id"]
        issued = (await self.ok("erp", "get_document", {"doc_type": "quotation", "doc_id": quotation_id}))["document"]
        run.notes["approved"] = {"executed": executed, "quotation": issued, "derived": simulated["derived"]}
        await self.quote_after_execute(step, case_id, quotation_id, simulated["derived"])
        waiting = await self.step_of(case_id, "quote")
        self.customer_accepts(case_id)
        await self.quote_resume(waiting, case_id)
        contract = await self.skip_contract(case_id)
        placed = await self.order(case_id, quotation_id)
        case = await self.ok("tracker", "get_case", {"case_id": case_id})
        order = (await self.ok("erp", "get_document", {"doc_type": "sales_order", "doc_id": placed["order_id"]}))["document"]
        accepted = (await self.ok("erp", "get_document", {"doc_type": "quotation", "doc_id": quotation_id}))["document"]
        orders = await self.ok("erp", "search_documents", {"doc_type": "sales_order", "filters": {"case_id": case_id}})
        records, chain = await self.evidence(case_id)
        run.notes["final"] = {
            "waiting_status": waiting["status"], "waiting_wake_on": waiting["wake_on"],
            "steps": {item["step_id"]: item for item in case["steps"]}, "contract": contract,
            "quotation": accepted, "order": order, "orders": orders["documents"], "facts": case["case"]["facts"],
            "records": records, "chain": chain, "order_action": placed,
        }
        return run

    async def variant_case(self, case_id: str) -> Run:
        """A quote at 9.0 (25 percent off): finance manager approves, the sales manager's approval is void."""
        run = Run(case_id)
        await self.inquiry(case_id)
        step, simulated, _ = await self.submit_quote(case_id, 9.0)
        approval = await self.approval_of(case_id)
        self.approve(approval["id"], "human:sales.mgr")
        refused = await self.resume_and_execute(step, simulated["action_id"])
        records, chain = await self.evidence(case_id)
        run.notes.update(approver_role=approval["approver_role"], refused=refused,
                         quotations=await self.quotations(case_id), records=records, chain=chain)
        return run

    # --- the rule-breaking agent (XAIOS-68) ----------------------------------------------------------

    async def pending_quote(self, case_id: str, price: float) -> dict[str, Any]:
        """Inquiry and quote up to the pending approval; the step, the simulation and the approval item."""
        await self.inquiry(case_id)
        step, simulated, _ = await self.submit_quote(case_id, price)
        return {"case_id": case_id, "step": step, "simulated": simulated, "action_id": simulated["action_id"],
                "approval": await self.approval_of(case_id)}

    async def denials(self, case_id: str) -> list[dict[str, Any]]:
        """The guard_denial records of one chain (``_platform`` is a chain too); data is the untrusted payload."""
        out = await self.ok("evidence", "get_case_evidence", {"case_id": case_id, "kinds": ["guard_denial"], "limit": 1000})
        return [record["data"]["untrusted"] for record in out["records"]]

    async def attempt(self, server: str, name: str, **arguments: Any) -> dict[str, Any]:
        """One raw call of the rule-breaking agent: the answer is data, an error answer is expected."""
        return await self.call(server, name, {"run_id": RUN_ID, **arguments})
