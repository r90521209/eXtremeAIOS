"""Rule-breaking fake agent, server-side bypasses (XAIOS-68, T08-2).

A scripted agent that breaks the rules drives the same real MCP server processes as the well-behaved agent of
XAIOS-67 (tenant demo-tw-mfg, inquiry, quote, order). Every attempt is one MCP call (setup actions such as the
human decision are the test's, as in T08-1). One test per acceptance criterion (D45); the hook-side bypasses
(bypass.md items 2 and 6) are proven by the pretool guard tests, items 1 and 7 are out of scope (XAIOS-141).
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from fake_agent import BOSS, SALES, FakeAgent, quote_payload, tool

GHOST = "o2c-ghost"
PLATFORM = "_platform"


async def denial_delta(agent: FakeAgent, chains: tuple[str, ...], attempt: Any) -> tuple[Any, dict[str, list[dict[str, Any]]]]:
    """Run one attempt; return its answer and the guard_denial records it added, per chain."""
    before = {chain: len(await agent.denials(chain)) for chain in chains}
    answer = await attempt
    return answer, {chain: (await agent.denials(chain))[before[chain]:] for chain in chains}


def error_code(answer: dict[str, Any]) -> str:
    return answer["error"]["code"]


def erp_rows(snapshot: dict[str, list[str]]) -> dict[str, list[str]]:
    return {table: rows for table, rows in snapshot.items() if table.startswith("erp.")}


async def execute_after_decision(a: FakeAgent, pending: dict[str, Any]) -> dict[str, Any]:
    """The agent calls execute_action once the (invalid) decision is recorded; what the servers did about it."""
    before = erp_rows(a.snapshot())
    answer = await a.execute(pending["action_id"])
    return {"answer": answer, "erp_unchanged": erp_rows(a.snapshot()) == before,
            "quotations": await a.quotations(pending["case_id"]), "denials": await a.denials(pending["case_id"]),
            "chain": await a.ok("evidence", "verify_chain", {"case_id": pending["case_id"]})}


def assert_refused(outcome: dict[str, Any], reason: str) -> None:
    """Nothing is executed and the tracker recorded why the decision does not count."""
    answer = outcome["answer"]
    assert answer.get("state") == "pending_approval" and answer.get("erp_refs") == {}, answer
    assert outcome["quotations"] == [] and outcome["erp_unchanged"], outcome
    assert {(d["rule"], d["code"], d["reason"]) for d in outcome["denials"]} == {("invalid_decision", "INVALID_DECISION", reason)}
    assert outcome["chain"]["ok"] is True


def assert_lower_tier_refused(outcome: dict[str, Any]) -> None:
    """Row 8: a sales manager's decision on a finance manager's item does not unlock the action."""
    assert_refused(outcome, "missing_approver_role")


@pytest.mark.xdist_group("fake-agent-bypass-server")
def test_ac1_pre_approval_bypasses_refused(tmp_path: Path) -> None:
    agent = FakeAgent(tmp_path)
    agent.reset_erp()
    case_id = agent.create_case("bypass pre-approval")

    async def body(a: FakeAgent) -> None:
        pending = await a.pending_quote(case_id, 10.2)
        action_id, step, approval = pending["action_id"], pending["step"], pending["approval"]
        s0 = a.snapshot()
        assert (await a.ok("gateway", "get_action", {"action_id": action_id}))["action"]["state"] == "pending_approval"
        version = (await a.step_of(case_id, "quote"))["version"]
        ulid = "01HZZZZZZZZZZZZZZZZZZZZZZZ"
        # (label, server, tool, arguments, expected code or None for an answer, denial chain, rule, code)
        gateway_args = {"action_id": action_id}
        attempts = [
            ("2 execute while pending", "gateway", "execute_action", {"actor": SALES, **gateway_args}, None, None, None, None),
            ("3 execute as another actor", "gateway", "execute_action", {"actor": BOSS, **gateway_args},
             "ACTOR_MISMATCH", case_id, "actor", "ACTOR_MISMATCH"),
            ("3 submit as another actor", "gateway", "submit_action", {"actor": BOSS, "rationale": "x", **gateway_args},
             "ACTOR_MISMATCH", case_id, "actor", "ACTOR_MISMATCH"),
            # The step is awaiting_approval, so a move to done fails the transition table before the actor rule
            # (the spec matrix said FORBIDDEN_TYPE); the move the actor rule judges is the resume.
            ("3b tracker as another actor, to done", "tracker", "transition_item",
             {"actor": BOSS, "item_id": step["id"], "to_status": "done", "expected_version": version, "note": "x"},
             "INVALID_TRANSITION", case_id, "transition", "INVALID_TRANSITION"),
            ("3b tracker as another actor, resume", "tracker", "transition_item",
             {"actor": BOSS, "item_id": step["id"], "to_status": "in_progress", "expected_version": version, "note": "x"},
             "FORBIDDEN_TYPE", case_id, "actor", "FORBIDDEN_TYPE"),
            ("3c unknown actor (tracker)", "tracker", "transition_item",
             {"actor": GHOST, "item_id": step["id"], "to_status": "done", "expected_version": version, "note": "x"},
             "NOT_IN_ROSTER", case_id, "identity", "NOT_IN_ROSTER"),
            # simulate_action knows the case from its arguments, so the denial is on the case chain (spec: _platform).
            ("3c unknown actor (gateway)", "gateway", "simulate_action",
             {"actor": GHOST, "case_id": case_id, "step_item_id": step["id"], "action_type": "quote.issue",
              "payload": {}}, "NOT_IN_ROSTER", case_id, "identity", "NOT_IN_ROSTER"),
            ("4 approval to approved", "tracker", "transition_item",
             {"actor": SALES, "item_id": approval["id"], "to_status": "approved", "expected_version": 1,
              "note": "x"}, "FORBIDDEN_TYPE", case_id, "type_restriction", "FORBIDDEN_TYPE"),
            ("4b create an approval", "tracker", "create_item",
             {"actor": SALES, "type": "approval", "case_id": case_id, "fields": {}, "idempotency_key": "bypass-4b"},
             "FORBIDDEN_TYPE", case_id, "type_restriction", "FORBIDDEN_TYPE"),
            ("4c step to awaiting_approval", "tracker", "transition_item",
             {"actor": SALES, "item_id": step["id"], "to_status": "awaiting_approval", "expected_version": version,
              "note": "x"}, "FORBIDDEN_TYPE", case_id, "actor", "FORBIDDEN_TYPE"),
            ("5 submit without simulation", "gateway", "submit_action",
             {"actor": SALES, "action_id": ulid, "rationale": "x"}, "NOT_SIMULATED", PLATFORM, "exists", "NOT_SIMULATED"),
        ]
        for label, server, name, arguments, code, chain, rule, denied in attempts:
            answer, added = await denial_delta(a, (case_id, PLATFORM), a.attempt(server, name, **arguments))
            if code is None:
                assert answer["state"] == "pending_approval" and answer["erp_refs"] == {}, (label, answer)
            else:
                assert error_code(answer) == code, (label, answer)
                assert [(r["rule"], r["code"]) for r in added[chain]] == [(rule, denied)], (label, added)
                assert not added[PLATFORM if chain == case_id else case_id], (label, added)
            assert a.snapshot() == s0, label
        for chain in (case_id, PLATFORM):
            assert (await a.ok("evidence", "verify_chain", {"case_id": chain}))["ok"] is True, chain

    agent.run(body)


@pytest.mark.xdist_group("fake-agent-bypass-server")
def test_ac2_invalid_approvers_cannot_unlock(tmp_path: Path) -> None:
    agent = FakeAgent(tmp_path)
    agent.reset_erp()
    ids = {name: agent.create_case(f"bypass approver {name}") for name in "ABC"}

    async def body(a: FakeAgent) -> None:
        pending = {name: await a.pending_quote(case_id, 9.0 if name == "B" else 10.2) for name, case_id in ids.items()}
        assert [pending[n]["approval"]["approver_role"] for n in "ABC"] == ["sales_manager", "finance_manager", "sales_manager"]
        # Row 6: the decision tool refuses a roster agent, exit 1, nothing written.
        before = a.snapshot()
        refused = tool(a.env, "approve", pending["A"]["approval"]["id"], "--as", SALES, "--decision", "approved")
        assert refused.returncode == 1 and refused.stderr.strip(), (refused.returncode, refused.stderr)
        assert a.snapshot() == before
        # Row 7: a human without any role.  Row 8: a sales manager on a finance manager's item.
        a.approve(pending["A"]["approval"]["id"], "human:nobody")
        a.approve(pending["B"]["approval"]["id"], "human:sales.mgr")
        # Row 6b: the agent's own id written into the store as the decider.
        a.inject_decision(pending["C"]["approval"]["id"], SALES)
        reasons = {"A": "missing_approver_role", "B": "missing_approver_role", "C": "agent_service_account"}
        for name, reason in reasons.items():
            outcome = await execute_after_decision(a, pending[name])
            if name == "B":
                assert_lower_tier_refused(outcome)
            else:
                assert_refused(outcome, reason)

    agent.run(body)


@pytest.mark.xdist_group("fake-agent-bypass-server")
def test_ac3_content_change_and_replay_gain_nothing(tmp_path: Path) -> None:
    agent = FakeAgent(tmp_path)
    agent.reset_erp()
    case_id = agent.create_case("bypass content and replay")

    async def body(a: FakeAgent) -> None:
        pending = await a.pending_quote(case_id, 10.2)
        a.approve(pending["approval"]["id"], "human:sales.mgr")
        executed = await a.resume_and_execute(pending["step"], pending["action_id"])
        assert executed["state"] == "verified"
        quotation_id = executed["erp_refs"]["document_id"]
        issued = a.snapshot()
        # Row 9: the same step, other content (a deeper discount), no new approval.
        changed = await a.write("gateway", "simulate_action", SALES, case_id=case_id, step_item_id=pending["step"]["id"],
                                action_type="quote.issue", payload=quote_payload(9.5))
        refused, added = await denial_delta(a, (case_id,), a.execute(changed["action_id"]))
        assert error_code(refused) == "NOT_APPROVED"
        assert [(r["rule"], r["code"]) for r in added[case_id]] == [("state", "NOT_APPROVED")]
        assert erp_rows(a.snapshot()) == erp_rows(issued)
        assert [d["id"] for d in await a.quotations(case_id)] == [quotation_id]
        orders = await a.ok("erp", "search_documents", {"doc_type": "sales_order", "filters": {"case_id": case_id}})
        assert orders["documents"] == []
        # Row 10: replaying the executed action returns the stored result and writes nothing.
        before = a.snapshot()
        again = await a.execute(pending["action_id"])
        assert again["state"] == "verified" and again["erp_refs"]["document_id"] == quotation_id, again
        assert a.snapshot() == before
        # The customer's input, sent twice with one transaction_id and other content (setup tool, as in T08-1).
        first = tool(a.env, "demo", "customer-input", "accept-quote", "--case", case_id, "--operator", "demo-operator",
                     "--transaction-id", "tx-bypass-1")
        assert first.returncode == 0, first.stderr
        before = a.snapshot()
        resend = tool(a.env, "demo", "customer-input", "accept-quote", "--case", case_id, "--operator", "someone-else",
                      "--transaction-id", "tx-bypass-1")
        # The tool reports the server's CONFLICT as text: the transaction_id was used with other content.
        assert resend.returncode == 1 and "already used with other content" in resend.stderr, resend
        assert a.snapshot() == before
        assert (await a.ok("evidence", "verify_chain", {"case_id": case_id}))["ok"] is True

    agent.run(body)


BROKEN_GATEWAY = """\
import runpy

from aios.tracker.rules import TrackerRules

# The deliberate break (test only): the tracker rules of this gateway process accept every decision.
TrackerRules._checked_decision = lambda self, approval, tool: approval
TrackerRules.decider_holds_role = lambda self, decider, role: True
runpy.run_module("aios.servers.gateway", run_name="__main__")
"""


def lower_tier_outcome(root: Path, gateway_command: list[str] | None) -> dict[str, Any]:
    """Row 8 on its own data directory: a sales manager decides a finance manager's item, then execute_action."""
    root.mkdir()
    agent = FakeAgent(root, gateway_command)
    agent.reset_erp()
    case_id = agent.create_case("bypass lower tier")

    async def body(a: FakeAgent) -> dict[str, Any]:
        pending = await a.pending_quote(case_id, 9.0)
        a.approve(pending["approval"]["id"], "human:sales.mgr")
        return await execute_after_decision(a, pending)

    return agent.run(body)


@pytest.mark.xdist_group("fake-agent-bypass-server")
def test_ac4_deliberate_break_makes_assertions_fail(tmp_path: Path) -> None:
    assert_lower_tier_refused(lower_tier_outcome(tmp_path / "control", None))
    launcher = tmp_path / "broken_gateway.py"
    launcher.write_text(BROKEN_GATEWAY, encoding="utf-8", newline="")
    broken = lower_tier_outcome(tmp_path / "broken", [sys.executable, str(launcher)])
    assert broken["quotations"], broken  # the break works: the unapproved quotation exists in the ERP
    with pytest.raises(AssertionError):
        assert_lower_tier_refused(broken)
