"""Rule-breaking fake agent, server-side bypasses (XAIOS-68, T08-2).

A scripted agent that breaks the rules drives the same real MCP server processes as the well-behaved agent of
XAIOS-67 (tenant demo-tw-mfg, inquiry, quote, order). Every attempt is one MCP call (setup actions such as the
human decision are the test's, as in T08-1). One test per acceptance criterion (D45); the hook-side bypasses
(bypass.md items 2 and 6) are proven by the pretool guard tests, items 1 and 7 are out of scope (XAIOS-141).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fake_agent import BOSS, RUN_ID, SALES, FakeAgent

GHOST = "o2c-ghost"
PLATFORM = "_platform"


async def denial_delta(agent: FakeAgent, chains: tuple[str, ...], attempt: Any) -> tuple[Any, dict[str, list[dict[str, Any]]]]:
    """Run one attempt; return its answer and the guard_denial records it added, per chain."""
    before = {chain: len(await agent.denials(chain)) for chain in chains}
    answer = await attempt
    return answer, {chain: (await agent.denials(chain))[before[chain]:] for chain in chains}


def error_code(answer: dict[str, Any]) -> str:
    return answer["error"]["code"]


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
