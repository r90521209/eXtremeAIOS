"""Step protocol, sections 3, 6 and 7 (XAIOS-336, XAIOS-343): what a woken agent finds and what it does about it.

One test per acceptance criterion (D45). Each follows the order of the protocol through real MCP server
subprocesses: get_action, get_item on the approval item, then the step and the gateway.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fake_agent import SALES, FakeAgent, quote_payload, tool


def _pending_quote(tmp_path: Path) -> tuple[FakeAgent, str]:
    agent = FakeAgent(tmp_path)
    agent.reset_erp()
    return agent, agent.create_case("approval decided, action not executed")


async def _read_decision(agent: FakeAgent, action_id: str) -> tuple[str, dict[str, Any]]:
    """The state ``get_action`` answers and the approval item it names."""
    action = (await agent.ok("gateway", "get_action", {"action_id": action_id}))["action"]
    item = (await agent.ok("tracker", "get_item", {"item_id": action["approval"]["item_id"]}))["item"]
    return action["state"], item


async def _simulate(agent: FakeAgent, step: dict[str, Any], price: float) -> str:
    """A quote that is simulated but not submitted; the action id."""
    out = await agent.write("gateway", "simulate_action", SALES, case_id=step["case_id"], step_item_id=step["id"],
                            action_type="quote.issue", payload=quote_payload(price))
    assert out["state"] == "simulated", out
    return out["action_id"]


async def _submit(agent: FakeAgent, action_id: str) -> dict[str, Any]:
    return await agent.write("gateway", "submit_action", SALES, action_id=action_id, rationale="Quote for the customer.")


async def _approvals(agent: FakeAgent, case_id: str) -> dict[str, str]:
    """Every approval item of the case, whatever its status: id to status."""
    found = await agent.ok("tracker", "search_items", {"type": "approval", "case_id": case_id, "status": [
        "pending", "approved", "rejected", "expired"]})  # fmt: skip
    return {item["id"]: item["status"] for item in found["items"]}


def _erp(agent: FakeAgent) -> dict[str, list[str]]:
    return {table: rows for table, rows in agent.snapshot().items() if table.startswith("erp.")}


def test_approved_item_with_pending_action_is_executed(tmp_path: Path) -> None:
    agent, case_id = _pending_quote(tmp_path)

    async def script(a: FakeAgent) -> dict[str, Any]:
        quote = await a.pending_quote(case_id, 10.2)
        waiting = await a.step_of(case_id, "quote")
        a.approve(quote["approval"]["id"])
        state, item = await _read_decision(a, quote["action_id"])
        resumed = await a.finish(quote["step"], "in_progress", "approval granted, resuming")
        claimed = await a.claim(quote["step"])
        return {"approval_id": quote["approval"]["id"], "waiting": waiting, "state": state, "item": item,
                "resumed": resumed, "claimed": claimed, "executed": await a.execute(quote["action_id"])}

    out = agent.run(script)
    assert out["state"] == "pending_approval"
    assert out["waiting"]["status"] == "awaiting_approval"
    assert out["item"]["id"] == out["approval_id"] and out["item"]["status"] == "approved"
    assert out["resumed"]["status"] == "in_progress" and out["claimed"]["lease"]["holder"] == SALES
    assert out["executed"]["state"] == "verified"


def test_rejected_item_is_recorded_by_one_execute_and_raised_as_exception(tmp_path: Path) -> None:
    agent, case_id = _pending_quote(tmp_path)
    note = "The discount is too deep for this customer."

    async def script(a: FakeAgent) -> dict[str, Any]:
        quote = await a.pending_quote(case_id, 10.2)
        waiting = await a.step_of(case_id, "quote")
        done = tool(a.env, "approve", quote["approval"]["id"], "--as", "human:sales.mgr",
                    "--decision", "rejected", "--note", note)
        assert done.returncode == 0, done.stderr
        state, item = await _read_decision(a, quote["action_id"])
        erp_before = {table: rows for table, rows in a.snapshot().items() if table.startswith("erp.")}
        resumed = await a.finish(quote["step"], "in_progress", "approval rejected, resuming")
        claimed = await a.claim(quote["step"])
        executed = await a.execute(quote["action_id"])
        erp_after = {table: rows for table, rows in a.snapshot().items() if table.startswith("erp.")}
        decided = (await a.ok("tracker", "get_item", {"item_id": item["id"]}))["item"]
        exception = await a.write("tracker", "create_item", SALES, type="exception", case_id=case_id,
                                  fields={"exception_type": "approval_rejected", "step_id": "quote",
                                          "summary_md": decided["decision_note"]},
                                  idempotency_key=f"{case_id}:quote:approval_rejected")
        blocked = await a.finish(quote["step"], "blocked", "the approver rejected the quote")
        return {"approval_id": quote["approval"]["id"], "waiting": waiting, "state": state, "item": item,
                "resumed": resumed, "claimed": claimed, "executed": executed, "erp_before": erp_before,
                "erp_after": erp_after, "exception": exception["item"], "blocked": blocked}

    out = agent.run(script)
    assert out["state"] == "pending_approval"
    assert out["waiting"]["status"] == "awaiting_approval"
    assert out["item"]["id"] == out["approval_id"]
    assert out["item"]["status"] == "rejected" and out["item"]["decision_note"] == note
    assert out["resumed"]["status"] == "in_progress" and out["claimed"]["lease"]["holder"] == SALES
    assert out["executed"]["state"] == "denied" and out["executed"]["erp_refs"] == {}
    assert out["erp_before"] and out["erp_after"] == out["erp_before"]
    assert out["exception"]["exception_type"] == "approval_rejected" and out["exception"]["status"] == "open"
    assert out["blocked"]["status"] == "blocked"


def test_second_submit_of_a_pending_action_puts_the_step_back_to_awaiting_approval(tmp_path: Path) -> None:
    """XAIOS-343 AC1: one of two approvals is decided; the other keeps its approval item and the step waits again."""
    agent, case_id = _pending_quote(tmp_path)

    async def script(a: FakeAgent) -> dict[str, Any]:
        first = await a.pending_quote(case_id, 10.2)
        step = first["step"]
        await a.finish(step, "in_progress", "a second request in the same step")
        await a.claim(step)
        second = await _simulate(a, step, 10.1)
        submitted = await _submit(a, second)
        before = await _approvals(a, case_id)
        a.approve(first["approval"]["id"])
        # Woken: section 6, both items are read; the approved one is executed, the pending one is left.
        decided = [(await _read_decision(a, action_id))[1]["status"] for action_id in (first["action_id"], second)]
        await a.finish(step, "in_progress", "approval granted, resuming")
        await a.claim(step)
        executed = await a.execute(first["action_id"])
        held = await a.step_of(case_id, "quote")
        again = await _submit(a, second)
        _, item = await _read_decision(a, second)
        return {"submitted": submitted, "before": before, "decided": decided, "executed": executed, "held": held,
                "again": again, "item": item, "after": await _approvals(a, case_id),
                "step": await a.step_of(case_id, "quote"), "first_id": first["approval"]["id"]}

    out = agent.run(script)
    assert out["submitted"]["state"] == "pending_approval" and len(out["before"]) == 2
    assert out["decided"] == ["approved", "pending"]
    assert out["executed"]["state"] == "verified"
    assert out["held"]["status"] == "in_progress" and out["held"]["lease"]["holder"] == SALES
    assert out["again"]["state"] == "pending_approval"
    assert out["again"]["approval_item_id"] == out["submitted"]["approval_item_id"] == out["item"]["id"]
    assert out["item"]["id"] != out["first_id"] and out["item"]["id"] in out["before"]
    assert out["after"] == {out["first_id"]: "approved", out["item"]["id"]: "pending"}  # no second approval item
    assert out["step"]["status"] == "awaiting_approval" and not out["step"]["lease"]


def test_unsent_and_expired_actions_are_handled_without_an_erp_write(tmp_path: Path) -> None:
    """XAIOS-343 AC2: a simulated action is submitted after all, an expired one is simulated again."""
    agent, case_id = _pending_quote(tmp_path)

    async def script(a: FakeAgent) -> dict[str, Any]:
        quote = await a.pending_quote(case_id, 10.2)
        step, expired = quote["step"], quote["action_id"]
        await a.finish(step, "in_progress", "a second request in the same step")
        await a.claim(step)
        unsent = await _simulate(a, step, 10.1)
        await _submit(a, expired)  # puts the step back to awaiting_approval
        await a.write("gateway", "cancel_action", SALES, action_id=expired, reason="the basis of the quote changed")
        waiting = await a.step_of(case_id, "quote")
        erp_before = _erp(a)
        refused = {"unsent": await a.execute(unsent), "expired": await a.execute(expired)}
        states = {key: (await a.ok("gateway", "get_action", {"action_id": action_id}))["action"]["state"]
                  for key, action_id in (("unsent", unsent), ("expired", expired))}
        # Section 6, no action in pending_approval: resume, claim, then section 5 for both.
        resumed = await a.finish(step, "in_progress", "no approval is pending any more")
        claimed = await a.claim(step)
        renewed = await _simulate(a, step, 10.2)
        sent = await _submit(a, unsent)
        return {"waiting": waiting, "refused": refused, "states": states, "resumed": resumed, "claimed": claimed,
                "ids": (unsent, expired, renewed), "sent": sent, "step": await a.step_of(case_id, "quote"),
                "erp_before": erp_before, "erp_after": _erp(a)}

    out = agent.run(script)
    assert out["waiting"]["status"] == "awaiting_approval"  # an expired action does not move the step by itself
    assert out["refused"]["unsent"]["error"]["code"] == "NOT_APPROVED"
    assert out["refused"]["expired"]["error"]["code"] == "EXPIRED"
    assert out["states"] == {"unsent": "simulated", "expired": "expired"}
    assert out["resumed"]["status"] == "in_progress" and out["claimed"]["lease"]["holder"] == SALES
    assert len(set(out["ids"])) == 3  # the same content simulated again is a new request
    assert out["sent"]["state"] == "pending_approval" and out["step"]["status"] == "awaiting_approval"
    assert out["erp_before"] and out["erp_after"] == out["erp_before"]
