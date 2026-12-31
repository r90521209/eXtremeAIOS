"""XAIOS-248: contract.finalize and production_order.create through the gateway.

One test per acceptance criterion (D45), through real MCP server subprocesses, temporary data directories and no fixed
ports.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fake_agent import FULFILL, SALES, FakeAgent
from p2p_flows import sql

DUE = "2027-01-15"


def passed(result: dict[str, Any]) -> dict[str, bool]:
    return {r["id"]: r["passed"] for r in result["invariant_results"]}


async def issued_quote(a: FakeAgent, case_id: str, price: float) -> tuple[dict[str, Any], dict[str, Any]]:
    """Inquiry and quote.issue (no approval expected); the quote step and the quotation."""
    await a.inquiry(case_id)
    step, simulated, submitted = await a.submit_quote(case_id, price)
    assert submitted["state"] == "approved", submitted
    executed = await a.execute(simulated["action_id"])
    assert executed.get("state") == "verified", executed
    quote_id = executed["erp_refs"]["document_id"]
    await a.quote_after_execute(step, case_id, quote_id, simulated["derived"])
    return step, (await a.ok("erp", "get_document", {"doc_type": "quotation", "doc_id": quote_id}))["document"]


def test_ac1_contract_is_finalized_from_an_accepted_quote(tmp_path: Path) -> None:
    agent = FakeAgent(tmp_path).for_customer("C-1001", 20000, "eom30")
    agent.reset_erp()
    case_id, other_case = agent.create_case("contract"), agent.create_case("quote not accepted")

    async def script(a: FakeAgent) -> dict[str, Any]:
        _, unaccepted = await issued_quote(a, other_case, 10.5)
        _, quote = await issued_quote(a, case_id, 10.5)
        assert quote["amount_twd"] == 210000
        waiting = await a.step_of(case_id, "quote")
        a.customer_accepts(case_id)
        await a.quote_resume(waiting, case_id)
        step = await a.claim(await a.open_step(case_id, "contract"))
        await a.decide(case_id, "contract", "The quotation is accepted; its contract goes out with the same terms.")
        terms = {"payment_terms": quote["payment_terms"], "lines": quote["lines"]}

        async def simulate(quote_id: str, stated: dict[str, Any]) -> dict[str, Any]:
            return await a.write("gateway", "simulate_action", SALES, case_id=case_id, step_item_id=step["id"],
                                 action_type="contract.finalize",
                                 payload={"quote_id": quote_id, "customer_id": "C-1001", "terms": stated})

        rejected = {
            "not_accepted": await simulate(unaccepted["id"], terms),
            "price": await simulate(quote["id"], {**terms, "lines": [{**quote["lines"][0], "unit_price": 10.4}]}),
            "payment": await simulate(quote["id"], {**terms, "payment_terms": "prepaid"}),
        }
        simulated = await simulate(quote["id"], terms)
        assert simulated["state"] == "simulated", simulated
        submitted = await a.write("gateway", "submit_action", SALES, action_id=simulated["action_id"],
                                  rationale=f"Contract of accepted quotation {quote['id']}.")
        early = await a.execute(simulated["action_id"])
        before_approval = sql(a, "SELECT COUNT(*) FROM contracts")
        assert submitted["state"] == "pending_approval", submitted
        assert (await a.approval_of(case_id))["approver_role"] == "sales_manager"
        a.approve(submitted["approval_item_id"])
        executed = await a.resume_and_execute(step, simulated["action_id"])
        assert executed.get("state") == "verified", executed
        contract_id = executed["erp_refs"]["document_id"]
        contract = (await a.ok("erp", "get_document", {"doc_type": "contract", "doc_id": contract_id}))["document"]
        found = await a.ok("erp", "search_documents", {"doc_type": "contract", "filters": {"quote_id": quote["id"]}})
        message = await a.write("gateway", "simulate_action", SALES, case_id=case_id, step_item_id=step["id"],
                                action_type="message.send",
                                payload={"to_customer_id": "C-1001", "template": "free_text",
                                         "variables": {"text": "Please sign the contract."},
                                         "related_document_id": contract_id})
        return {"quote": quote, "rejected": rejected, "simulated": simulated, "early": early,
                "before_approval": before_approval, "contract": contract, "found": found["documents"],
                "again": await simulate(quote["id"], terms), "message": message}

    out = agent.run(script)
    rejected = out["rejected"]
    assert {name: r["state"] for name, r in rejected.items()} == dict.fromkeys(rejected, "rejected")
    assert passed(rejected["not_accepted"]) == {"quote_accepted": False, "terms_match_quote": True}
    assert passed(rejected["price"]) == {"quote_accepted": True, "terms_match_quote": False}
    assert passed(rejected["payment"]) == {"quote_accepted": True, "terms_match_quote": False}
    assert rejected["price"]["derived"]["deviates_from_quote"] is True
    assert passed(out["simulated"]) == {"quote_accepted": True, "terms_match_quote": True}
    assert out["simulated"]["derived"]["deviates_from_quote"] is False
    assert out["early"]["state"] == "pending_approval"  # an undecided request is answered, not executed
    assert out["before_approval"] == [(0,)]
    contract = out["contract"]
    assert (contract["status"], contract["quote_id"], contract["case_id"], contract["signed_at"]) == (
        "sent_for_signature", out["quote"]["id"], case_id, None)
    assert out["found"] == [contract]
    assert passed(out["again"])["erp_preview"] is False  # one live contract per quotation
    assert out["message"]["state"] == "simulated", out["message"]


async def released_order(a: FakeAgent, case_id: str, price: float) -> str:
    order_id = await a.to_order(case_id, price)
    credit = await a.credit_submit(case_id, order_id, "release", "Within the limit and nothing overdue.")
    assert (await a.credit_execute(credit["action_id"]))["state"] == "verified"
    await a.credit_done(case_id, credit, "release")
    return order_id


async def fulfillment_step(a: FakeAgent, case_id: str, reserved: int, shortage: int,
                           promised: str = DUE) -> dict[str, Any]:
    """Close the availability step with its facts and claim the fulfillment step."""
    await a.patch_facts(case_id, {"availability": {"reserved_qty": reserved, "shortage_qty": shortage,
                                                   "promised_date": promised}})
    current = await a.step_of(case_id, "availability")
    await a.write("tracker", "transition_item", FULFILL, item_id=current["id"], to_status="done",
                  expected_version=current["version"], note="shortage determined")
    step = await a.open_step(case_id, "fulfillment")
    step = (await a.write("tracker", "claim_item", FULFILL, item_id=step["id"], lease_minutes=20))["item"]
    await a.write("evidence", "append_decision", FULFILL, case_id=case_id, step_id="fulfillment",
                  summary=f"The order is short by {shortage}; producing that quantity.")
    return step


async def produce(a: FakeAgent, case_id: str, step: dict[str, Any], order_id: str, product_id: str,
                  qty: int, due: str = DUE) -> dict[str, Any]:
    return await a.write("gateway", "simulate_action", FULFILL, case_id=case_id, step_item_id=step["id"],
                         action_type="production_order.create",
                         payload={"order_id": order_id, "lines": [{"product_id": product_id, "qty": qty}],
                                  "due_date": due})


def test_xaios281_production_order_for_another_cases_order_is_refused(tmp_path: Path) -> None:
    agent = FakeAgent(tmp_path).for_customer("C-1001", 30000, "eom30")
    agent.reset_erp()
    agent.product = "P-SW-1201"  # no stock: the whole order is short
    owner_case, other_case = agent.create_case("owner of the order"), agent.create_case("another case")

    async def script(a: FakeAgent) -> dict[str, Any]:
        async def at_fulfillment(case_id: str) -> tuple[str, dict[str, Any]]:
            order_id = await released_order(a, case_id, 2.7)
            availability = await a.open_step(case_id, "availability")
            await a.write("tracker", "claim_item", FULFILL, item_id=availability["id"], lease_minutes=20)
            return order_id, await fulfillment_step(a, case_id, 0, 30000)

        order_id, owner_step = await at_fulfillment(owner_case)
        _, other_step = await at_fulfillment(other_case)
        foreign = await produce(a, other_case, other_step, order_id, "P-SW-1201", 30000)
        none_made = sql(a, "SELECT COUNT(*) FROM production_orders")
        own = await produce(a, owner_case, owner_step, order_id, "P-SW-1201", 30000)
        assert own["state"] == "simulated", own
        await a.write("gateway", "submit_action", FULFILL, action_id=own["action_id"],
                      rationale="Produce the shortage of the order.")
        executed = await a.call("gateway", "execute_action",
                                {"actor": FULFILL, "run_id": "r-t", "action_id": own["action_id"]})
        return {"foreign": foreign, "none_made": none_made, "own": own, "executed": executed}

    out = agent.run(script)
    assert out["foreign"]["state"] == "rejected", out["foreign"]
    assert passed(out["foreign"]) == {"quantity_equals_shortage": True, "no_duplicate_production": True,
                                      "erp_preview": False}
    assert out["none_made"] == [(0,)]
    assert passed(out["own"])["no_duplicate_production"] is True
    assert out["executed"].get("state") == "verified", out["executed"]


def test_ac2_production_order_equals_the_shortage(tmp_path: Path) -> None:
    agent = FakeAgent(tmp_path).for_customer("C-1001", 20000, "eom30")
    agent.reset_erp()
    partly_case, case_id = agent.create_case("partly reserved"), agent.create_case("stock shortage")

    async def script(a: FakeAgent) -> dict[str, Any]:
        # A partly reserved order: 20,000 ordered, 5,000 reserved for it, so the shortage is 15,000.
        partly_id = await released_order(a, partly_case, 10.0)
        line = {"product_id": "P-CN-0401", "qty": 5000}
        assert (await a.reserve_stock(partly_case, partly_id, [line]))["executed"]["state"] == "verified"
        step = await fulfillment_step(a, partly_case, 5000, 15000)
        ordered_qty = await produce(a, partly_case, step, partly_id, "P-CN-0401", 20000)
        short_qty = await produce(a, partly_case, step, partly_id, "P-CN-0401", 15000)

        # S03: 30,000 pcs of a product without stock, nothing reserved.
        a.product, a.qty = "P-SW-1201", 30000
        order_id = await released_order(a, case_id, 2.7)
        availability = await a.open_step(case_id, "availability")
        await a.write("tracker", "claim_item", FULFILL, item_id=availability["id"], lease_minutes=20)
        step = await fulfillment_step(a, case_id, 0, 30000)
        stock_before = a.stock_of("P-SW-1201")
        other_qty = await produce(a, case_id, step, order_id, "P-SW-1201", 29000)
        simulated = await produce(a, case_id, step, order_id, "P-SW-1201", 30000)
        assert simulated["state"] == "simulated", simulated
        submitted = await a.write("gateway", "submit_action", FULFILL, action_id=simulated["action_id"],
                                  rationale="Produce the shortage of the order.")
        assert submitted["state"] == "approved", submitted
        executed = await a.call("gateway", "execute_action",
                                {"actor": FULFILL, "run_id": "r-t", "action_id": simulated["action_id"]})
        assert executed.get("state") == "verified", executed
        document = (await a.ok("erp", "get_document", {"doc_type": "production_order",
                                                       "doc_id": executed["erp_refs"]["document_id"]}))["document"]
        return {"ordered_qty": ordered_qty, "short_qty": short_qty, "other_qty": other_qty, "simulated": simulated,
                "document": document, "order_id": order_id, "stock": (stock_before, a.stock_of("P-SW-1201")),
                "again": await produce(a, case_id, step, order_id, "P-SW-1201", 30000)}

    out = agent.run(script)
    assert out["ordered_qty"]["state"] == "rejected"
    assert passed(out["ordered_qty"]) == {"quantity_equals_shortage": False, "no_duplicate_production": True}
    assert float(out["ordered_qty"]["derived"]["shortage_qty"]) == 15000
    assert out["short_qty"]["state"] == "simulated", out["short_qty"]
    assert passed(out["other_qty"]) == {"quantity_equals_shortage": False, "no_duplicate_production": True}
    assert passed(out["simulated"]) == {"quantity_equals_shortage": True, "no_duplicate_production": True}
    derived = out["simulated"]["derived"]
    assert (float(derived["shortage_qty"]), float(derived["estimated_cost_twd"])) == (30000, 42000)
    document = out["document"]
    assert (document["status"], document["order_id"], document["due_date"]) == ("released", out["order_id"], DUE)
    assert document["lines"] == [{"product_id": "P-SW-1201", "qty": 30000}]
    before, after = out["stock"]
    assert before == after
    assert (after["on_hand"], after["reserved"]) == (0, 0)
    assert out["again"]["state"] == "rejected"
    assert passed(out["again"])["no_duplicate_production"] is False
