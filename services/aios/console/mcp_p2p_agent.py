"""MCP helpers of the scripted, well-behaved P2P fake agent (XAIOS-180, Epic XAIOS-179; moved here by XAIOS-324).

Same plumbing as :class:`aios.console.mcp_agent.McpAgent` (real MCP server subprocesses, the data directory of the
caller, no fixed ports); the P2P roster identities and the P2P human command ``aios.tools.p2p_demo`` instead of the
O2C ones. PA-1: requisition and budget check; PA-2: supplier selection, RFQ, quote comparison and award; PA-3:
purchase order, supplier confirmation and the skipped contract; PA-4: goods receipt and inspection; PA-5: supplier
invoice intake, three-way match and accounts payable; PA-6: payment proposal, human authorization, execution,
remittance advice and bank reconciliation. XAIOS-249 adds the purchase contract of a large order.

Product code (the demo script runner) and the tests share this module. It holds no way to decide an approval: an
action the policy sends to a person stops after ``gateway_submit``, and the caller goes on with ``gateway_resume``
once somebody else has decided. The tests' ``P2pAgent`` (``tests/integration/p2p_agent.py``) adds the decision.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import yaml

from aios.adapters.erp.mock import sim_clock
from aios.console.mcp_agent import REPO, RUN_ID, TENANT, McpAgent, tool

P2P_BOSS, P2P_REQUISITION, P2P_SOURCING = "p2p-orchestrator", "p2p-requisition", "p2p-sourcing"
P2P_RECEIVING, P2P_PAYABLES, P2P_TREASURY = "p2p-receiving", "p2p-payables", "p2p-treasury"
VERIFIER = "assurance-verifier"
P01_TEXT = "生產課需要銅合金帶料 M-CU-01 300 kg，12/10 前到廠。"
P02_TEXT = "M-CU-01 1,200 kg，12/20 前。"  # assurance/scenarios.p2p.yaml, P02
P2P_REQUESTER, P2P_MATERIAL = "E-2001", "M-CU-01"  # who asks and for what in every demo requisition
P01_QTY, P02_QTY = 300, 1200  # kg


class P2pMcpAgent(McpAgent):
    """P2P step protocol for the requisition and sourcing roles."""

    def requisition_command(self, text: str = P01_TEXT, requester: str = P2P_REQUESTER,
                            handler: str | None = None, title: str | None = None) -> str:
        """The human command; returns the new case id (it stands for the employee, not an agent action).

        ``handler`` is the D77 handler marker written when the case is opened; ``title`` names the case.
        """
        done = tool(self.env, "p2p_demo", "requisition", "--data-dir", str(self.data_root),
                    "--requester", requester, "--text", text, *(["--handler", handler] if handler else []),
                    *(["--title", title] if title else []))
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def supplier_quote_command(self, case_id: str, supplier_id: str, unit_price: str, *extra: str) -> str:
        """The human command standing in for one supplier's reply; returns what it printed."""
        done = tool(self.env, "p2p_demo", "supplier-quote", "--data-dir", str(self.data_root),
                    "--case", case_id, "--supplier", supplier_id, "--unit-price", unit_price, *extra)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def po_confirmation_command(self, case_id: str, po_id: str) -> str:
        """The human command standing in for the supplier confirming the order; returns what it printed."""
        done = tool(self.env, "p2p_demo", "po-confirmation", "--data-dir", str(self.data_root),
                    "--case", case_id, "--po", po_id)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def contract_signature_command(self, case_id: str, contract_id: str) -> str:
        """The human command standing in for the supplier signing the contract; returns what it printed."""
        done = tool(self.env, "p2p_demo", "contract-signature", "--data-dir", str(self.data_root),
                    "--case", case_id, "--contract", contract_id)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def goods_delivery_command(self, case_id: str, po_id: str) -> str:
        """The human command standing in for the supplier delivering the order in full; returns what it printed."""
        done = tool(self.env, "p2p_demo", "goods-delivery", "--data-dir", str(self.data_root),
                    "--case", case_id, "--po", po_id)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def inspection_result_command(self, case_id: str, receipt_id: str) -> str:
        """The human command entering "inspection passed"; returns what it printed."""
        done = tool(self.env, "p2p_demo", "inspection-result", "--data-dir", str(self.data_root),
                    "--case", case_id, "--receipt", receipt_id)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    def supplier_invoice_command(self, case_id: str, po_id: str, bank_account: str | None = None,
                                 note: str | None = None) -> str:
        """The human command standing in for the supplier's invoice; returns what it printed."""
        extra = (["--bank-account", bank_account] if bank_account else []) + (["--note", note] if note else [])
        done = tool(self.env, "p2p_demo", "supplier-invoice", "--data-dir", str(self.data_root),
                    "--case", case_id, "--po", po_id, *extra)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    async def p2p_step(self, case_id: str, step_id: str, actor: str = P2P_REQUISITION) -> dict[str, Any]:
        """The orchestrator opens the step; the role agent claims it."""
        opened = await self.write("tracker", "create_item", P2P_BOSS, type="step", case_id=case_id,
                                  fields={"step_id": step_id}, idempotency_key=f"{case_id}:{step_id}")
        return (await self.write("tracker", "claim_item", actor, item_id=opened["item"]["id"], lease_minutes=20))["item"]

    async def p2p_facts(self, case_id: str, facts: dict[str, Any], actor: str) -> None:
        case = (await self.ok("tracker", "get_case", {"case_id": case_id}))["case"]
        await self.write("tracker", "patch_case_facts", actor, case_id=case_id, patch=facts,
                         expected_version=case["version"])

    async def p2p_move(self, case_id: str, step: dict[str, Any], to_status: str, note: str,
                       actor: str, **extra: Any) -> None:
        current = await self.step_of(case_id, step["step_id"])
        await self.write("tracker", "transition_item", actor, item_id=step["id"], to_status=to_status,
                         expected_version=current["version"], note=note, **extra)

    async def p2p_finish(self, case_id: str, step: dict[str, Any], facts: dict[str, Any], note: str,
                         actor: str = P2P_REQUISITION) -> None:
        await self.p2p_facts(case_id, facts, actor)
        await self.p2p_move(case_id, step, "done", note, actor)

    async def gateway_action(self, case_id: str, step: dict[str, Any], action_type: str, payload: dict[str, Any],
                             rationale: str, actor: str = P2P_REQUISITION) -> dict[str, Any]:
        """decision, simulate, submit and execute of an action the policy approves; returns the three answers."""
        action = await self.gateway_submit(case_id, step, action_type, payload, rationale, actor)
        assert action["submitted"]["state"] == "approved", action["submitted"]
        return await self.gateway_execute(action, actor)

    async def gateway_submit(self, case_id: str, step: dict[str, Any], action_type: str, payload: dict[str, Any],
                             rationale: str, actor: str = P2P_REQUISITION) -> dict[str, Any]:
        """decision, simulate and submit; the simulation and the submission (approved, or waiting for a person)."""
        await self.write("evidence", "append_decision", actor, case_id=case_id,
                         step_id=step["step_id"], summary=rationale)
        simulated = await self.write("gateway", "simulate_action", actor, case_id=case_id,
                                     step_item_id=step["id"], action_type=action_type, payload=payload)
        assert simulated["state"] == "simulated", simulated
        submitted = await self.write("gateway", "submit_action", actor, action_id=simulated["action_id"],
                                     rationale=rationale)
        return {"simulated": simulated, "submitted": submitted}

    async def gateway_execute(self, action: dict[str, Any], actor: str = P2P_REQUISITION) -> dict[str, Any]:
        """Execute a submitted action; the gateway refuses it unless it is approved."""
        executed = await self.call("gateway", "execute_action", {"actor": actor, "run_id": RUN_ID,
                                                                 "action_id": action["simulated"]["action_id"]})
        assert executed.get("state") == "verified", executed
        return {**action, "executed": executed}

    async def requisition_and_budget(self, case_id: str, qty: int = P01_QTY, needed_in_days: int = 24) -> dict[str, Any]:
        """PA-1: the requisition becomes structured (P01 defaults) and its budget is committed."""
        made = await self.requisition(case_id, qty, needed_in_days)
        request = await self.budget_request(case_id, made["requisition"]["id"], made["cost_center"])
        return {**made, **await self.budget_committed(case_id, request, await self.gateway_action(case_id, **request))}

    async def requisition(self, case_id: str, qty: int = P01_QTY, needed_in_days: int = 24) -> dict[str, Any]:
        """The requisition step: the request becomes a structured requisition."""
        requester = (await self.ok("erp", "get_requester", {"requester_id": P2P_REQUESTER}))["requester"]
        material = (await self.ok("erp", "get_material", {"material_id": P2P_MATERIAL}))["material"]
        cost_center = requester["cost_centers"][0]  # derived from the requester's master record
        budget_before = await self.ok("erp", "get_budget", {"cost_center": cost_center})
        step = await self.p2p_step(case_id, "requisition")
        with self.in_context():  # 24 days after the ERP date: 2026-12-10 for the seed's start date, in any year
            needed_on = sim_clock.ErpClock().now().date() + timedelta(days=needed_in_days)
        needed_by = needed_on.isoformat()
        payload = {"requester_id": requester["id"], "cost_center": cost_center, "needed_by": needed_by,
                   "justification": f"Production needs the copper alloy strip by {needed_on:%m/%d}.",
                   "lines": [{"material_id": material["id"], "qty": qty}]}
        created = await self.gateway_action(
            case_id, step, "purchase_requisition.create", payload,
            f"Map the request to {material['id']} x {qty} {material['uom']} for {cost_center}, needed by {needed_by}.")
        requisition_id = created["executed"]["erp_refs"]["document_id"]
        requisition = (await self.ok("erp", "get_document", {"doc_type": "purchase_requisition",
                                                              "doc_id": requisition_id}))["document"]
        estimate = float(created["simulated"]["derived"]["estimated_amount_twd"])
        await self.p2p_finish(case_id, step, {"requisition": {
            "id": requisition_id, "items": [{"material_id": material["id"], "qty": qty}], "needed_by": needed_by,
            "cost_center": cost_center, "estimated_amount_twd": estimate}}, f"requisition {requisition_id} created")
        return {"requisition": requisition, "created": created, "budget_before": budget_before, "cost_center": cost_center}

    async def budget_request(self, case_id: str, requisition_id: str, cost_center: str) -> dict[str, Any]:
        """The budget_check step, opened and claimed; what ``budget.commit`` is submitted with."""
        step = await self.p2p_step(case_id, "budget_check")
        return {"step": step, "action_type": "budget.commit", "payload": {"requisition_id": requisition_id},
                "rationale": f"Commit the estimate of requisition {requisition_id} against {cost_center}.",
                "actor": P2P_REQUISITION}

    async def budget_committed(self, case_id: str, request: dict[str, Any], committed: dict[str, Any]) -> dict[str, Any]:
        """The executed budget commitment: record the budget facts and finish the step."""
        cost_center = (await self.case_of(case_id))["facts"]["requisition"]["cost_center"]
        budget_after = await self.ok("erp", "get_budget", {"cost_center": cost_center})
        case = await self.ok("tracker", "get_case", {"case_id": case_id})
        await self.p2p_finish(case_id, request["step"], {"budget": {
            "commitment_id": committed["executed"]["erp_refs"]["document_id"],
            "remaining_twd": float(budget_after["remaining_twd"]),
            "within_budget": not committed["simulated"]["derived"]["over_budget"],
            "within_requester_limit": not committed["simulated"]["derived"]["requester_limit_exceeded"]}},
            "budget committed")
        records, _ = await self.evidence(case_id)
        return {"committed": committed, "records": records, "budget_after": budget_after,
                "open_approvals": case["open_approvals"]}

    # --- sourcing (PA-2) ----------------------------------------------------------------------

    async def case_of(self, case_id: str) -> dict[str, Any]:
        return (await self.ok("tracker", "get_case", {"case_id": case_id}))["case"]

    async def documents(self, doc_type: str, **filters: str) -> list[dict[str, Any]]:
        found = await self.ok("erp", "search_documents", {"doc_type": doc_type, "filters": filters, "limit": 100})
        return found["documents"]

    async def suppliers(self, material_id: str, only_approved: bool) -> list[dict[str, Any]]:
        arguments = {"material_id": material_id, "only_approved": only_approved}
        return (await self.ok("erp", "find_suppliers", arguments))["suppliers"]

    async def supplier_selection(self, case_id: str) -> None:
        """Shortlist the approved, unblocked suppliers of the requisition's material."""
        facts = (await self.case_of(case_id))["facts"]
        material_id = facts["requisition"]["items"][0]["material_id"]
        supplier_ids = [s["id"] for s in await self.suppliers(material_id, only_approved=True)]
        step = await self.p2p_step(case_id, "supplier_selection", P2P_SOURCING)
        done = await self.gateway_action(
            case_id, step, "sourcing.shortlist",
            {"requisition_id": facts["requisition"]["id"], "supplier_ids": supplier_ids,
             "single_source_justification": None},
            f"Approved, unblocked suppliers of {material_id}: {', '.join(supplier_ids)}.", P2P_SOURCING)
        event_id = done["executed"]["erp_refs"]["document_id"]
        await self.p2p_finish(case_id, step, {"sourcing": {
            "event_id": event_id, "candidate_supplier_ids": supplier_ids, "single_source": False}},
            f"sourcing event {event_id}", P2P_SOURCING)

    async def send_to_supplier(self, case_id: str, step: dict[str, Any], supplier_id: str, template: str,
                               rfq: dict[str, Any]) -> dict[str, Any]:
        """One supplier message about the RFQ; every value comes from the ERP."""
        supplier = next(s for s in await self.suppliers(rfq["lines"][0]["material_id"], only_approved=False)
                        if s["id"] == supplier_id)
        variables = {"contact_name": supplier["contact_name"]["untrusted"], "rfq_id": rfq["id"]}
        if template == "rfq_request":
            variables["quote_deadline"] = rfq["quote_deadline"]
        payload = {"to_supplier_id": supplier_id, "template": template, "variables": variables,
                   "related_document_id": rfq["id"]}
        await self.gateway_action(case_id, step, "supplier_message.send", payload,
                                  f"{template} of {rfq['id']} to {supplier_id}.", P2P_SOURCING)
        return payload

    async def rfq_and_wait(self, case_id: str) -> dict[str, Any]:
        """Issue the RFQ, send it to every shortlisted supplier and wait for the replies."""
        facts = (await self.case_of(case_id))["facts"]
        requisition = (await self.ok("erp", "get_document", {"doc_type": "purchase_requisition",
                                                              "doc_id": facts["requisition"]["id"]}))["document"]
        rules = yaml.safe_load((REPO / "config" / "tenants" / TENANT / "policy" / "business-rules.yaml")
                               .read_text(encoding="utf-8"))
        with self.in_context():
            today = sim_clock.ErpClock().now().date()  # the ERP date, in whatever year the run started (XAIOS-210)
        deadline = (today + timedelta(days=rules["procurement"]["quote_deadline_days"])).isoformat()
        step = await self.p2p_step(case_id, "rfq", P2P_SOURCING)
        issued = await self.gateway_action(
            case_id, step, "rfq.issue",
            {"sourcing_event_id": facts["sourcing"]["event_id"], "lines": requisition["lines"], "quote_deadline": deadline},
            f"Same lines to every shortlisted supplier, replies by {deadline}.", P2P_SOURCING)
        rfq = (await self.ok("erp", "get_document", {"doc_type": "rfq",
                                                     "doc_id": issued["executed"]["erp_refs"]["document_id"]}))["document"]
        for supplier_id in facts["sourcing"]["candidate_supplier_ids"]:
            sent = await self.send_to_supplier(case_id, step, supplier_id, "rfq_request", rfq)
        await self.p2p_facts(case_id, {"rfq": {"id": rfq["id"]}}, P2P_SOURCING)
        await self.wait_for_quotes(case_id, step)
        return {"step": step, "rfq": rfq, "last_message": sent}

    async def wait_for_quotes(self, case_id: str, step: dict[str, Any]) -> None:
        """No wake_at: the event comes once all suppliers replied, and late suppliers are not handled yet."""
        await self.p2p_move(case_id, step, "waiting", "waiting for the quotes", P2P_SOURCING,
                            wake_on=["supplier.quote_received"])

    async def compare_and_award(self, case_id: str) -> None:
        """Woken by supplier.quote_received: compare on total cost, award the cheapest, tell the others."""
        rfq_id = (await self.case_of(case_id))["facts"]["rfq"]["id"]
        rfq = (await self.ok("erp", "get_document", {"doc_type": "rfq", "doc_id": rfq_id}))["document"]
        quotes = await self.documents("supplier_quote", rfq_id=rfq_id)
        totals = {q["id"]: q["lines"][0]["qty"] * q["lines"][0]["unit_price"] for q in quotes}
        best = min(quotes, key=lambda q: totals[q["id"]])
        step = await self.step_of(case_id, "rfq")
        await self.p2p_move(case_id, step, "in_progress", "woken by supplier.quote_received", P2P_SOURCING)
        await self.write("tracker", "claim_item", P2P_SOURCING, item_id=step["id"], lease_minutes=20)
        comparison = "; ".join(f"{q['supplier_id']} total {totals[q['id']]:.0f} delivery {q['delivery_date']}"
                               for q in quotes)
        await self.gateway_action(
            case_id, step, "rfq.award",
            {"rfq_id": rfq_id, "quote_id": best["id"], "rationale": f"Lowest total cost. {comparison}."},
            f"Award {best['supplier_id']}. {comparison}.", P2P_SOURCING)
        for quote in quotes:
            if quote["id"] != best["id"]:
                await self.send_to_supplier(case_id, step, quote["supplier_id"], "rfq_regret", rfq)
        await self.p2p_finish(case_id, step, {"rfq": {
            "quotes_received": len(quotes), "awarded_quote_id": best["id"],
            "awarded_supplier_id": best["supplier_id"], "awarded_amount_twd": totals[best["id"]]}},
            f"RFQ {rfq_id} awarded to {best['supplier_id']}", P2P_SOURCING)

    # --- purchase order and contract (PA-3) -----------------------------------------------------

    async def purchase_order_and_wait(self, case_id: str) -> dict[str, Any]:
        """Issue the order of the awarded quote, send it to that supplier and wait for its confirmation."""
        request = await self.po_request(case_id)
        return await self.purchase_order_sent(case_id, request, await self.gateway_action(case_id, **request))

    async def po_request(self, case_id: str) -> dict[str, Any]:
        """The purchase_order step, opened and claimed; what ``purchase_order.issue`` is submitted with."""
        rfq_facts = (await self.case_of(case_id))["facts"]["rfq"]
        rfq_id, quote_id, supplier_id = rfq_facts["id"], rfq_facts["awarded_quote_id"], rfq_facts["awarded_supplier_id"]
        step = await self.p2p_step(case_id, "purchase_order", P2P_SOURCING)
        return {"step": step, "action_type": "purchase_order.issue",
                "payload": {"rfq_id": rfq_id, "quote_id": quote_id, "delivery_address": "SITE-TY"},
                "rationale": f"Order the awarded quote {quote_id} of {supplier_id}, delivery to SITE-TY.",
                "actor": P2P_SOURCING}

    async def purchase_order_sent(self, case_id: str, request: dict[str, Any], issued: dict[str, Any]) -> dict[str, Any]:
        """The issued order: send it to the supplier, record the facts and wait for the confirmation."""
        step = request["step"]
        supplier_id = (await self.case_of(case_id))["facts"]["rfq"]["awarded_supplier_id"]
        po_id = issued["executed"]["erp_refs"]["document_id"]
        order = (await self.ok("erp", "get_document", {"doc_type": "purchase_order", "doc_id": po_id}))["document"]
        supplier = next(s for s in await self.suppliers(order["lines"][0]["material_id"], only_approved=False)
                        if s["id"] == supplier_id)
        message = {"to_supplier_id": supplier_id, "template": "purchase_order", "related_document_id": po_id,
                   "variables": {"contact_name": supplier["contact_name"]["untrusted"], "po_id": po_id,
                                 "promised_date": order["promised_date"]}}
        await self.gateway_action(case_id, step, "supplier_message.send", message,
                                  f"Send purchase order {po_id} to {supplier_id}.", P2P_SOURCING)
        await self.p2p_facts(case_id, {"po": {
            "id": po_id, "supplier_id": supplier_id, "amount_twd": float(order["amount_twd"]),
            "payment_terms": order["payment_terms"], "promised_date": order["promised_date"]}}, P2P_SOURCING)
        await self.p2p_move(case_id, step, "waiting", "waiting for the supplier to confirm",
                            P2P_SOURCING, wake_on=["supplier.po_confirmed"])
        return {"step": step, "po_id": po_id, "issued": issued, "message": message}

    async def po_confirmed(self, case_id: str) -> None:
        """Woken by supplier.po_confirmed: the order is confirmed, the step is finished."""
        order = (await self.documents("purchase_order", case_id=case_id))[0]
        assert order["status"] == "confirmed", order
        step = await self.step_of(case_id, "purchase_order")
        await self.p2p_move(case_id, step, "in_progress", "woken by supplier.po_confirmed", P2P_SOURCING)
        await self.write("tracker", "claim_item", P2P_SOURCING, item_id=step["id"], lease_minutes=20)
        await self.p2p_move(case_id, step, "done", f"purchase order {order['id']} confirmed", P2P_SOURCING)

    async def skip_contract(self, case_id: str) -> dict[str, Any]:
        """The orchestrator skips the contract step by rule; the decision cites the fact the rule reads."""
        po = (await self.case_of(case_id))["facts"]["po"]
        opened = await self.write("tracker", "create_item", P2P_BOSS, type="step", case_id=case_id,
                                  fields={"step_id": "contract"}, idempotency_key=f"{case_id}:contract")
        await self.write(
            "evidence", "append_decision", P2P_BOSS, case_id=case_id, step_id="contract",
            summary=f"The order amount {po['amount_twd']:.0f} is within the contract skip threshold; skipping.",
            data_refs=[{"type": "case_fact", "id": "case.po.amount_twd"}])
        skipped = await self.write("tracker", "transition_item", P2P_BOSS, item_id=opened["item"]["id"],
                                   to_status="cancelled", expected_version=opened["item"]["version"],
                                   outcome="skipped", note="the order amount is within the contract skip threshold")
        return skipped["item"]

    async def contract_and_wait(self, case_id: str) -> str:
        """A large order: finalize the contract with the order's terms and wait for the supplier's signature."""
        request = await self.contract_request(case_id)
        return await self.contract_finalized(case_id, request, await self.gateway_action(case_id, **request))

    async def contract_request(self, case_id: str) -> dict[str, Any]:
        """The contract step, opened and claimed; what ``purchase_contract.finalize`` is submitted with."""
        po_id = (await self.case_of(case_id))["facts"]["po"]["id"]
        order = await self.document("purchase_order", po_id)
        step = await self.p2p_step(case_id, "contract", P2P_SOURCING)
        return {"step": step, "action_type": "purchase_contract.finalize",
                "payload": {"po_id": po_id, "terms": {"payment_terms": order["payment_terms"], "lines": order["lines"]}},
                "rationale": f"Contract of {po_id} with the order's items, prices and payment terms.",
                "actor": P2P_SOURCING}

    async def contract_finalized(self, case_id: str, request: dict[str, Any], done: dict[str, Any]) -> str:
        """The finalized contract: wait for the supplier's signature; returns the contract id."""
        await self.p2p_move(case_id, request["step"], "waiting", "waiting for the supplier to sign", P2P_SOURCING,
                            wake_on=["supplier.contract_signed"])
        return str(done["executed"]["erp_refs"]["document_id"])

    async def contract_signed(self, case_id: str) -> None:
        """Woken by supplier.contract_signed: the contract is signed, the step is finished."""
        [contract] = await self.documents("purchase_contract", case_id=case_id)
        assert contract["status"] == "signed", contract
        step = await self.resume(case_id, "contract", P2P_SOURCING, "woken by supplier.contract_signed")
        await self.p2p_finish(case_id, step, {"contract": {"id": contract["id"], "signed_at": contract["signed_at"]}},
                              f"contract {contract['id']} signed", P2P_SOURCING)

    # --- goods receipt and inspection (PA-4) ----------------------------------------------------

    async def wait_for_delivery(self, case_id: str) -> None:
        """Open the receiving step and wait for the supplier's delivery."""
        step = await self.p2p_step(case_id, "goods_receipt", P2P_RECEIVING)
        await self.p2p_move(case_id, step, "waiting", "waiting for the delivery", P2P_RECEIVING,
                            wake_on=["supplier.goods_delivered"])

    async def goods_received(self, case_id: str) -> dict[str, Any]:
        """Woken by supplier.goods_delivered: post the receipt of the delivery note; the quantities are the note's."""
        po_id = (await self.case_of(case_id))["facts"]["po"]["id"]
        [note] = await self.documents("delivery_note", case_id=case_id, po_id=po_id)
        step = await self.step_of(case_id, "goods_receipt")
        await self.p2p_move(case_id, step, "in_progress", "woken by supplier.goods_delivered", P2P_RECEIVING)
        await self.write("tracker", "claim_item", P2P_RECEIVING, item_id=step["id"], lease_minutes=20)
        posted = await self.gateway_action(
            case_id, step, "goods_receipt.post", {"po_id": po_id, "delivery_note_id": note["id"]},
            f"Receive delivery note {note['id']} against {po_id}.", P2P_RECEIVING)
        derived = posted["simulated"]["derived"]
        receipt_id = posted["executed"]["erp_refs"]["document_id"]
        await self.p2p_finish(case_id, step, {"receipt": {
            "id": receipt_id, "received_qty": float(derived["received_qty"]), "short_qty": float(derived["short_qty"]),
            "received_at": note["delivered_at"]}}, f"goods receipt {receipt_id} posted", P2P_RECEIVING)
        return {"note": note, "posted": posted, "receipt_id": receipt_id}

    async def wait_for_inspection(self, case_id: str) -> None:
        """Open the inspection step and wait for the inspection report."""
        step = await self.p2p_step(case_id, "quality_inspection", P2P_RECEIVING)
        await self.p2p_move(case_id, step, "waiting", "waiting for the inspection", P2P_RECEIVING,
                            wake_on=["quality.inspection_completed"])

    async def inspection_recorded(self, case_id: str) -> dict[str, Any]:
        """Woken by quality.inspection_completed: record the decision the report supports."""
        receipt_id = (await self.case_of(case_id))["facts"]["receipt"]["id"]
        [report] = await self.documents("inspection_report", case_id=case_id, receipt_id=receipt_id)
        assert report["result"] == "pass", report
        step = await self.step_of(case_id, "quality_inspection")
        await self.p2p_move(case_id, step, "in_progress", "woken by quality.inspection_completed", P2P_RECEIVING)
        await self.write("tracker", "claim_item", P2P_RECEIVING, item_id=step["id"], lease_minutes=20)
        recorded = await self.gateway_action(
            case_id, step, "quality.record_result",
            {"receipt_id": receipt_id, "inspection_report_id": report["id"], "decision": "accept"},
            f"Inspection report {report['id']} passed; accept receipt {receipt_id}.", P2P_RECEIVING)
        derived = recorded["simulated"]["derived"]
        await self.p2p_finish(case_id, step, {"quality": {
            "result": "accept", "accepted_qty": float(derived["accepted_qty"]),
            "rejected_qty": float(derived["rejected_qty"])}}, f"inspection {report['id']} accepted", P2P_RECEIVING)
        return {"report": report, "recorded": recorded}

    # --- supplier invoice, three-way match and accounts payable (PA-5) --------------------------

    async def wait_for_invoice(self, case_id: str) -> None:
        """Open the invoice intake step and wait for the supplier's invoice."""
        step = await self.p2p_step(case_id, "invoice_matching", P2P_PAYABLES)
        await self.p2p_move(case_id, step, "waiting", "waiting for the supplier invoice", P2P_PAYABLES,
                            wake_on=["supplier.invoice_received"])

    async def invoice_received(self, case_id: str) -> dict[str, Any]:
        """Woken by supplier.invoice_received: register the invoice, or stop and open an exception if it is refused."""
        po_id = (await self.case_of(case_id))["facts"]["po"]["id"]
        [inbound] = await self.documents("inbound_invoice", case_id=case_id, po_id=po_id)
        step = await self.step_of(case_id, "invoice_matching")
        await self.p2p_move(case_id, step, "in_progress", "woken by supplier.invoice_received", P2P_PAYABLES)
        await self.write("tracker", "claim_item", P2P_PAYABLES, item_id=step["id"], lease_minutes=20)
        rationale = f"Register inbound invoice {inbound['id']} of {inbound['supplier_id']} against {po_id}."
        await self.write("evidence", "append_decision", P2P_PAYABLES, case_id=case_id,
                         step_id=step["step_id"], summary=rationale)
        simulated = await self.write(
            "gateway", "simulate_action", P2P_PAYABLES, case_id=case_id, step_item_id=step["id"],
            action_type="supplier_invoice.register", payload={"inbound_document_id": inbound["id"], "po_id": po_id})
        if simulated["state"] == "rejected":
            failed = {r["id"] for r in simulated["invariant_results"] if not r["passed"]}
            if failed & {"bank_account_matches_master", "tax_id_matches_master"}:
                kind = "suspected_fraud"
            else:
                kind = "duplicate_invoice" if "not_duplicate" in failed else "invoice_mismatch"
            opened = await self.write("tracker", "create_item", P2P_PAYABLES, type="exception", case_id=case_id,
                                      fields={"exception_type": kind, "step_id": "invoice_matching"},
                                      idempotency_key=f"{case_id}:{kind}")
            await self.p2p_move(case_id, step, "blocked", f"registration refused ({', '.join(sorted(failed))}); "
                                f"{kind} opened", P2P_PAYABLES)
            return {"simulated": simulated, "exception": opened["item"]}
        submitted = await self.write("gateway", "submit_action", P2P_PAYABLES, action_id=simulated["action_id"],
                                     rationale=rationale)
        assert submitted["state"] == "approved", submitted
        executed = await self.call("gateway", "execute_action", {"actor": P2P_PAYABLES, "run_id": RUN_ID,
                                                                 "action_id": simulated["action_id"]})
        assert executed.get("state") == "verified", executed
        invoice_id = executed["erp_refs"]["document_id"]
        await self.p2p_finish(case_id, step, {"invoice": {
            "id": invoice_id, "supplier_invoice_no": inbound["invoice_no"],
            "amount_twd": float(simulated["derived"]["amount_twd"]), "tax_twd": float(inbound["tax_twd"]),
            "bank_account_matches_master": bool(simulated["derived"]["bank_account_matches_master"])}},
            f"supplier invoice {invoice_id} registered, blocked for payment", P2P_PAYABLES)
        return {"simulated": simulated, "executed": executed, "invoice_id": invoice_id}

    async def three_way_match(self, case_id: str) -> dict[str, Any]:
        """Compare order, accepted receipt and invoice; the gateway computes the variances."""
        facts = (await self.case_of(case_id))["facts"]
        order = (await self.ok("erp", "get_document", {"doc_type": "purchase_order", "doc_id": facts["po"]["id"]}))["document"]
        invoice = (await self.ok("erp", "get_document", {"doc_type": "supplier_invoice",
                                                         "doc_id": facts["invoice"]["id"]}))["document"]
        figures = (f"order {order['lines'][0]['qty']} x {order['lines'][0]['unit_price']}, accepted "
                   f"{facts['quality']['accepted_qty']}, invoice {invoice['lines'][0]['qty']} x "
                   f"{invoice['lines'][0]['unit_price']}")
        step = await self.p2p_step(case_id, "three_way_match", P2P_PAYABLES)
        done = await self.gateway_action(case_id, step, "supplier_invoice.match", {"invoice_id": invoice["id"]},
                                         f"Three-way match of {invoice['id']}: {figures}.", P2P_PAYABLES)
        derived = done["simulated"]["derived"]
        await self.p2p_finish(case_id, step, {"match": {
            "status": "matched" if derived["within_tolerance"] else "matched_with_approved_variance",
            "qty_variance": float(derived["qty_variance"]), "price_variance_pct": float(derived["price_variance_pct"]),
            "amount_variance_twd": float(derived["amount_variance_twd"])}}, f"invoice {invoice['id']} matched",
            P2P_PAYABLES)
        return done

    async def accounts_payable(self, case_id: str) -> dict[str, Any]:
        """Post the matched invoice to AP; the gateway derives the due date from the order's payment terms."""
        invoice_id = (await self.case_of(case_id))["facts"]["invoice"]["id"]
        step = await self.p2p_step(case_id, "accounts_payable", P2P_PAYABLES)
        done = await self.gateway_action(case_id, step, "ap.post", {"invoice_id": invoice_id},
                                         f"Post matched invoice {invoice_id} to accounts payable.", P2P_PAYABLES)
        derived = done["simulated"]["derived"]
        await self.p2p_finish(case_id, step, {"ap": {
            "item_id": done["executed"]["erp_refs"]["document_id"], "open_twd": float(derived["amount_twd"]),
            "due_date": derived["due_date"]}}, f"AP item for {invoice_id} posted", P2P_PAYABLES)
        return done

    # --- payment and bank reconciliation (PA-6) --------------------------------------------------

    def payment_confirmation_command(self, case_id: str, payment_id: str) -> str:
        """The human command standing in for the bank confirming the payment; returns what it printed."""
        done = tool(self.env, "p2p_demo", "payment-confirmation", "--data-dir", str(self.data_root),
                    "--case", case_id, "--payment", payment_id)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    async def document(self, doc_type: str, doc_id: str) -> dict[str, Any]:
        return (await self.ok("erp", "get_document", {"doc_type": doc_type, "doc_id": doc_id}))["document"]

    async def resume(self, case_id: str, step_id: str, actor: str, note: str) -> dict[str, Any]:
        """A woken step: back to in_progress and claimed again."""
        step = await self.step_of(case_id, step_id)
        await self.p2p_move(case_id, step, "in_progress", note, actor)
        await self.write("tracker", "claim_item", actor, item_id=step["id"], lease_minutes=20)
        return step

    async def gateway_resume(self, case_id: str, request: dict[str, Any], action: dict[str, Any]) -> dict[str, Any]:
        """Woken after a person's approval: resume the step, claim it again, execute."""
        await self.resume(case_id, request["step"]["step_id"], request["actor"], "approval decided, resuming")
        return await self.gateway_execute(action, request["actor"])

    async def wait_for_due_date(self, case_id: str) -> str:
        """Open the proposal step and wait until the AP item is due (pay date = due date); returns ``wake_at``."""
        due = (await self.case_of(case_id))["facts"]["ap"]["due_date"]
        wake_at = f"{due}T00:00:00+00:00"
        step = await self.p2p_step(case_id, "payment_proposal", P2P_PAYABLES)
        await self.p2p_move(case_id, step, "waiting", f"waiting for the due date {due}", P2P_PAYABLES,
                            wake_on=["timer.due"], wake_at=wake_at)
        return wake_at

    async def payment_due(self, case_id: str) -> dict[str, Any]:
        """Woken by the timer: propose the payment of the open AP item."""
        item_id = (await self.case_of(case_id))["facts"]["ap"]["item_id"]
        step = await self.resume(case_id, "payment_proposal", P2P_PAYABLES, "woken on the due date")
        done = await self.gateway_action(case_id, step, "supplier_payment.propose", {"ap_item_id": item_id},
                                         f"AP item {item_id} is due; propose its open amount.", P2P_PAYABLES)
        derived = done["simulated"]["derived"]
        await self.p2p_finish(case_id, step, {"payment": {
            "proposal_id": done["executed"]["erp_refs"]["document_id"],
            "proposed_twd": float(derived["proposed_twd"]), "pay_date": derived["pay_date"]}},
            "payment proposed", P2P_PAYABLES)
        return done

    async def review_proposal(self, case_id: str) -> None:
        """The assurance verifier's independent review of the proposal step."""
        proposal = await self.document("payment_proposal", (await self.case_of(case_id))["facts"]["payment"]["proposal_id"])
        await self.write("evidence", "append_review", VERIFIER, case_id=case_id, step_id="payment_proposal",
                         verdict="pass", findings=[f"{proposal['id']}: amount and account agree with the ERP"])

    async def review_step(self, case_id: str, step_id: str, finding: str) -> None:
        """The assurance verifier's independent review of a step, written through the evidence server."""
        await self.write("evidence", "append_review", VERIFIER, case_id=case_id, step_id=step_id, verdict="pass",
                         findings=[finding])

    async def simulate_authorization(self, case_id: str, step: dict[str, Any]) -> dict[str, Any]:
        proposal_id = (await self.case_of(case_id))["facts"]["payment"]["proposal_id"]
        proposal = await self.document("payment_proposal", proposal_id)
        rationale = (f"授權付款建議 {proposal_id}：付款 {proposal['amount_twd']} 元給 {proposal['supplier_id']}，帳號 "
                     f"{proposal['bank_account']}，應付帳款 {proposal['ap_item_id']}，到期日 {proposal['pay_date']}。")
        await self.write("evidence", "append_decision", P2P_TREASURY, case_id=case_id,
                         step_id=step["step_id"], summary=rationale)
        return await self.write("gateway", "simulate_action", P2P_TREASURY, case_id=case_id, step_item_id=step["id"],
                                action_type="supplier_payment.authorize", payload={"proposal_id": proposal_id})

    async def submit_authorization(self, simulated: dict[str, Any], rationale: str =
                                   "Order, receipt, invoice and AP item agree; the proposal was reviewed.") -> dict[str, Any]:
        """Always waits for the finance manager."""
        submitted = await self.write("gateway", "submit_action", P2P_TREASURY, action_id=simulated["action_id"],
                                     rationale=rationale)
        assert submitted["state"] == "pending_approval", submitted
        return submitted

    async def execute_as_treasury(self, action_id: str) -> dict[str, Any]:
        return await self.call("gateway", "execute_action",
                               {"actor": P2P_TREASURY, "run_id": RUN_ID, "action_id": action_id})

    async def payment_authorized(self, case_id: str) -> None:
        """Woken after the finance manager's approval: execute the authorization and record it."""
        step = await self.step_of(case_id, "payment_approval")
        action_id = step["action_ids"][-1]
        await self.ok("gateway", "get_action", {"action_id": action_id})
        step = await self.resume(case_id, "payment_approval", P2P_TREASURY, "approval granted, resuming")
        executed = await self.execute_as_treasury(action_id)
        assert executed.get("state") == "verified", executed
        proposal = await self.document("payment_proposal", executed["erp_refs"]["document_id"])
        await self.p2p_finish(case_id, step, {"payment": {
            "authorized_by_role": proposal["authorized_role"], "authorized_at": proposal["authorized_at"]}},
            f"payment authorized by {proposal['authorized_by']}", P2P_TREASURY)

    async def send_payment_and_wait(self, case_id: str) -> str:
        """Execute the authorized proposal and wait for the bank; returns the payment id."""
        proposal_id = (await self.case_of(case_id))["facts"]["payment"]["proposal_id"]
        step = await self.p2p_step(case_id, "payment_execution", P2P_TREASURY)
        done = await self.gateway_action(case_id, step, "supplier_payment.execute", {"proposal_id": proposal_id},
                                         f"Send the authorized payment of {proposal_id}.", P2P_TREASURY)
        payment_id = done["executed"]["erp_refs"]["document_id"]
        await self.p2p_facts(case_id, {"payment": {
            "bank_payment_id": payment_id, "paid_twd": float(done["simulated"]["derived"]["amount_twd"])}},
            P2P_TREASURY)
        await self.p2p_move(case_id, step, "waiting", "waiting for the bank", P2P_TREASURY,
                            wake_on=["bank.payment_confirmed", "bank.payment_failed"])
        return str(payment_id)

    async def payment_confirmed(self, case_id: str) -> None:
        """Woken by bank.payment_confirmed: send the remittance advice and finish the step."""
        facts = (await self.case_of(case_id))["facts"]
        payment = await self.document("bank_payment", facts["payment"]["bank_payment_id"])
        assert payment["status"] == "confirmed", payment
        invoice = await self.document("supplier_invoice", facts["invoice"]["id"])
        material_id = facts["requisition"]["items"][0]["material_id"]
        supplier = next(s for s in await self.suppliers(material_id, only_approved=False)
                        if s["id"] == invoice["supplier_id"])
        step = await self.resume(case_id, "payment_execution", P2P_TREASURY, "woken by bank.payment_confirmed")
        await self.gateway_action(
            case_id, step, "supplier_message.send",
            {"to_supplier_id": supplier["id"], "template": "remittance_advice", "related_document_id": payment["id"],
             "variables": {"contact_name": supplier["contact_name"]["untrusted"],
                           "supplier_invoice_no": invoice["invoice_no"], "paid_twd": str(payment["amount_twd"]),
                           "paid_date": payment["confirmed_at"][:10]}},
            f"Remittance advice of payment {payment['id']}.", P2P_TREASURY)
        await self.p2p_finish(case_id, step, {"payment": {"confirmed_at": payment["confirmed_at"]}},
                              f"payment {payment['id']} confirmed", P2P_TREASURY)

    async def close_p2p_case(self, case_id: str) -> dict[str, Any]:
        """The orchestrator closes the case; the tracker refuses while a step, approval or exception is open."""
        case = await self.case_of(case_id)
        out = await self.write("tracker", "set_case_status", P2P_BOSS, case_id=case_id, to_status="closed",
                               expected_version=case["version"], note="every step is done or skipped")
        return out["case"]

    async def bank_reconciliation(self, case_id: str) -> dict[str, Any]:
        """Close the payment reconciliation of the order; the gateway computes the difference."""
        po_id = (await self.case_of(case_id))["facts"]["po"]["id"]
        step = await self.p2p_step(case_id, "bank_reconciliation", P2P_TREASURY)
        done = await self.gateway_action(case_id, step, "payment_reconciliation.close", {"po_id": po_id},
                                         f"Order, receipt, invoice, AP and bank of {po_id} agree.", P2P_TREASURY)
        await self.p2p_finish(case_id, step, {"recon": {
            "status": "closed",
            "open_difference_twd": float(done["simulated"]["derived"]["open_difference_twd"])}},
            f"payment of {po_id} reconciled", P2P_TREASURY)
        return done
