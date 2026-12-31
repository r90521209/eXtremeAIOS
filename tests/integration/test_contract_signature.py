"""XAIOS-267: the customer signs the O2C contract; the signed contract is a source of a sales order.

One test per acceptance criterion (D45), through real MCP server subprocesses, temporary data directories and no fixed
ports.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from fake_agent import SALES, FakeAgent, tool
from p2p_flows import sql
from test_o2c_contract_and_production import issued_quote, passed

SIGNED_EVENTS = "SELECT case_id, related_document_id FROM events WHERE type = 'contract.signed'"
CONTRACT_ROWS = "SELECT id, status, signed_at FROM contracts ORDER BY id"


async def sent_contract(a: FakeAgent, case_id: str) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Accepted quotation and approved contract.finalize; the claimed contract step, the quotation, the contract id."""
    _, quote = await issued_quote(a, case_id, 10.5)
    waiting = await a.step_of(case_id, "quote")
    a.customer_accepts(case_id)
    await a.quote_resume(waiting, case_id)
    step = await a.claim(await a.open_step(case_id, "contract"))
    await a.decide(case_id, "contract", "The quotation is accepted; its contract goes out with the same terms.")
    simulated = await a.write("gateway", "simulate_action", SALES, case_id=case_id, step_item_id=step["id"],
                              action_type="contract.finalize",
                              payload={"quote_id": quote["id"], "customer_id": "C-1001",
                                       "terms": {"payment_terms": quote["payment_terms"], "lines": quote["lines"]}})
    submitted = await a.write("gateway", "submit_action", SALES, action_id=simulated["action_id"],
                              rationale=f"Contract of accepted quotation {quote['id']}.")
    a.approve(submitted["approval_item_id"])
    executed = await a.resume_and_execute(step, simulated["action_id"])
    assert executed.get("state") == "verified", executed
    return step, quote, executed["erp_refs"]["document_id"]


def sign(a: FakeAgent, case_id: str, contract_id: str, transaction_id: str) -> subprocess.CompletedProcess[str]:
    """The human command standing in for the customer signing the contract."""
    return tool(a.env, "demo", "customer-input", "sign-contract", "--case", case_id, "--contract", contract_id,
                "--operator", "demo-operator", "--transaction-id", transaction_id)


def signature_evidence(a: FakeAgent, case_id: str) -> list[dict[str, Any]]:
    from aios.evidence import chain

    with a.in_context():
        records = chain.read(case_id, kinds=["external_input"])
    return [r["data"] for r in records if r["data"]["type"] == "customer_contract_signature"]


def wake_reason(a: FakeAgent, case_id: str) -> str | None:
    """What the dispatcher would wake the case for now (evaluated in this process; no agent is started)."""
    from aios.adapters.tracker.local import LocalTrackerAdapter
    from aios.dispatcher.run import Dispatcher

    with a.in_context():
        return Dispatcher(a.data_root).evaluate(LocalTrackerAdapter().get(case_id))[0]


def test_ac1_signature_marks_the_contract_and_raises_the_event(tmp_path: Path) -> None:
    agent = FakeAgent(tmp_path).for_customer("C-1001", 20000, "eom30")
    agent.reset_erp()
    case_id, cancelled_case = agent.create_case("signed"), agent.create_case("cancelled")

    async def script(a: FakeAgent) -> None:
        step, _, contract_id = await sent_contract(a, case_id)
        await a.finish(step, "waiting", "waiting for the customer's signature", wake_on=["contract.signed"])
        _, _, cancelled_id = await sent_contract(a, cancelled_case)
        from aios.adapters.erp.mock.writes import MockErpWriter

        with a.in_context():
            MockErpWriter().cancel_contract("ac1-cancel", contract_id=cancelled_id)

        assert wake_reason(a, case_id) is None
        wrong_case = sign(a, cancelled_case, contract_id, "sign-wrong-case")
        assert wrong_case.returncode == 1, wrong_case.stderr
        assert sql(a, SIGNED_EVENTS) == []

        first = sign(a, case_id, contract_id, "sign-1")
        assert first.returncode == 0, first.stderr
        rows = sql(a, CONTRACT_ROWS)
        status = {row[0]: row[1] for row in rows}
        assert status == {contract_id: "signed", cancelled_id: "cancelled"}
        assert all((row[2] is not None) is (row[0] == contract_id) for row in rows), rows
        assert sql(a, SIGNED_EVENTS) == [(case_id, contract_id)]
        evidence = signature_evidence(a, case_id)
        assert [data["transaction_id"] for data in evidence] == ["sign-1"]
        assert wake_reason(a, case_id) == "event_arrived"

        a.advance_clock(1)
        again = sign(a, case_id, contract_id, "sign-1")
        assert again.returncode == 0, again.stderr
        refused = sign(a, cancelled_case, cancelled_id, "sign-cancelled")
        assert refused.returncode == 1, refused.stderr
        assert sql(a, CONTRACT_ROWS) == rows  # signed_at unchanged, the cancelled contract untouched
        assert sql(a, SIGNED_EVENTS) == [(case_id, contract_id)]
        assert signature_evidence(a, case_id) == evidence
        assert signature_evidence(a, cancelled_case) == []

    agent.run(script)


async def order_step(a: FakeAgent, contract_step: dict[str, Any], case_id: str, contract_id: str,
                     signed: bool = True, signed_at: str = "2026-12-01T00:00:00Z") -> dict[str, Any]:
    """Record the contract facts, close the contract step and claim the order step.

    D70: the tracker refuses to close the contract step before the ERP shows the contract signed. A contract the
    customer has not signed is therefore played by an order step put into the tracker directly (a fixture shortcut,
    the contract step stays open): an agent may still record ``signed_at`` and the gateway must read the contract
    itself.
    """
    await a.patch_facts(case_id, {"contract": {"id": contract_id, "signed_at": signed_at}})
    if signed:
        await a.finish(contract_step, "done", "contract recorded")
        step = await a.claim(await a.open_step(case_id, "order"))
    else:
        from aios.adapters.tracker.local import LocalTrackerAdapter

        with a.in_context():
            created = LocalTrackerAdapter().create(
                "step", {"case_id": case_id, "process_id": "o2c", "step_id": "order", "role": "sales",
                         "status": "ready"}, f"{case_id}:order").item
        step = await a.claim(created)
    await a.decide(case_id, "order", "Creating the sales order with the lines and terms of the accepted quotation.")
    return step


async def simulate_order(a: FakeAgent, case_id: str, step: dict[str, Any], quote: dict[str, Any],
                         source_id: str, **changes: Any) -> dict[str, Any]:
    payload = {"customer_id": "C-1001", "source_document_id": source_id, "lines": quote["lines"],
               "payment_terms": quote["payment_terms"], "requested_date": None, **changes}
    return await a.write("gateway", "simulate_action", SALES, case_id=case_id, step_item_id=step["id"],
                         action_type="sales_order.create", payload=payload)


async def place_order(a: FakeAgent, simulated: dict[str, Any]) -> dict[str, Any]:
    """Submit and execute a simulated order; the order document."""
    assert simulated["state"] == "simulated", simulated
    submitted = await a.write("gateway", "submit_action", SALES, action_id=simulated["action_id"],
                              rationale="Identical lines and terms as the accepted quotation.")
    assert submitted["state"] == "approved", submitted
    executed = await a.execute(simulated["action_id"])
    assert executed.get("state") == "verified", executed
    return await a.order_of(executed["erp_refs"]["document_id"])


def erp_refusal(a: FakeAgent, case_id: str, quote: dict[str, Any], source_id: str, customer_id: str = "C-1001") -> str:
    """The rule by which the ERP write itself, behind the gateway, refuses an order from ``source_id``."""
    from aios.adapters.erp.mock.writes import IntegrityRejected, MockErpWriter

    with a.in_context(), pytest.raises(IntegrityRejected) as refused:
        MockErpWriter().create_sales_order(
            "probe", case_id=case_id, customer_id=customer_id, source_document_id=source_id, lines=quote["lines"],
            payment_terms=quote["payment_terms"], preview=True)
    return refused.value.check


def test_ac2_signed_contract_is_a_source_once(tmp_path: Path) -> None:
    agent = FakeAgent(tmp_path).for_customer("C-1001", 20000, "eom30")
    agent.reset_erp()
    case_id, quote_first_case = agent.create_case("contract first"), agent.create_case("quotation first")

    async def script(a: FakeAgent) -> None:
        contract_step, quote, contract_id = await sent_contract(a, case_id)
        step = await order_step(a, contract_step, case_id, contract_id, signed=False)
        unsigned = await simulate_order(a, case_id, step, quote, contract_id)
        assert unsigned["state"] == "rejected", unsigned
        assert passed(unsigned) == {"source_document_valid": False, "no_duplicate_order": True}
        assert erp_refusal(a, case_id, quote, contract_id) == "state"

        assert sign(a, case_id, contract_id, "sign-1").returncode == 0
        # A contract is compared with its quotation: another price, other terms or another customer are noticed.
        cheaper = [{**quote["lines"][0], "unit_price": 10.4}]
        for changes in ({"lines": cheaper}, {"payment_terms": "prepaid"}):
            changed = await simulate_order(a, case_id, step, quote, contract_id, **changes)
            assert changed["derived"]["deviates_from_quote"] is True, changes
        stranger = await simulate_order(a, case_id, step, quote, contract_id, customer_id="C-1002")
        assert stranger["state"] == "rejected", stranger
        assert passed(stranger) == {"source_document_valid": False, "no_duplicate_order": True}
        assert erp_refusal(a, case_id, quote, contract_id, "C-1002") == "reference"
        simulated = await simulate_order(a, case_id, step, quote, contract_id)
        assert passed(simulated) == {"source_document_valid": True, "no_duplicate_order": True}
        assert simulated["derived"]["deviates_from_quote"] is False
        order = await place_order(a, simulated)
        assert (order["credit_status"], order["source_document_id"]) == ("credit_hold", contract_id)
        from_quote = await simulate_order(a, case_id, step, quote, quote["id"])
        assert from_quote["state"] == "rejected", from_quote
        assert passed(from_quote) == {"source_document_valid": True, "no_duplicate_order": False}
        assert erp_refusal(a, case_id, quote, quote["id"]) == "state"

        # The other direction: the order is made from the quotation, then its signed contract is tried.
        contract_step, quote, contract_id = await sent_contract(a, quote_first_case)
        assert sign(a, quote_first_case, contract_id, "sign-2").returncode == 0
        step = await order_step(a, contract_step, quote_first_case, contract_id)
        await place_order(a, await simulate_order(a, quote_first_case, step, quote, quote["id"]))
        from_contract = await simulate_order(a, quote_first_case, step, quote, contract_id)
        assert passed(from_contract) == {"source_document_valid": True, "no_duplicate_order": False}
        assert erp_refusal(a, quote_first_case, quote, contract_id) == "state"

    agent.run(script)
