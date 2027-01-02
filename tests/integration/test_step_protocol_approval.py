"""Step protocol, section 6 "Woken later" (XAIOS-336): how a woken agent learns that a person has decided.

One test per acceptance criterion (D45). Each follows the order of section 6 through real MCP server
subprocesses: get_action, get_item on the approval item, then the step and the gateway.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fake_agent import SALES, FakeAgent, tool


def _pending_quote(tmp_path: Path) -> tuple[FakeAgent, str]:
    agent = FakeAgent(tmp_path)
    agent.reset_erp()
    return agent, agent.create_case("approval decided, action not executed")


async def _read_decision(agent: FakeAgent, action_id: str) -> tuple[str, dict[str, Any]]:
    """The state ``get_action`` answers and the approval item it names."""
    action = (await agent.ok("gateway", "get_action", {"action_id": action_id}))["action"]
    item = (await agent.ok("tracker", "get_item", {"item_id": action["approval"]["item_id"]}))["item"]
    return action["state"], item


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
