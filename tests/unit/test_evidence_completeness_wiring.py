"""XAIOS-137 AC1: check_step_completeness reads the real tracker and gateway sources.

A step whose action request only has a simulation record is reported incomplete, and ``missing``
names the evidence the action lacks. XAIOS-297 AC2: a review stored as a blob is still read, by
rule R6 and by ``supplier_payment.authorize``. XAIOS-296 AC3..AC5: a ``tool_intent`` stands in for a
lost ``tool_call`` in rule R5 (D72). Everything lives under ``tmp_path``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import context
from aios.common.config import load_for_service
from aios.evidence import chain
from aios.evidence.spool import ingest
from aios.gateway.actions import supplier_payment_authorize
from aios.gateway.store import ActionStore
from aios.servers import evidence

TENANT = "demo-tw-mfg"
AGENT = {"type": "agent", "id": "sales-agent"}
HOOKS = Path(__file__).resolve().parents[2] / ".claude" / "hooks"


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AIOS_RUN_ID", "run-1")
    monkeypatch.setenv("AIOS_MODE", "build")
    context._reset_for_tests()
    yield
    context._reset_for_tests()


class _ProposalErp:
    """The reads ``supplier_payment.authorize`` derives from: one open, unblocked payment proposal."""

    def __init__(self, case_id: str) -> None:
        self.proposal = {
            "id": "PP-1", "case_id": case_id, "status": "proposed", "amount_twd": 100, "supplier_id": "S-1",
            "ap_item_id": "AP-1", "bank_account": "001", "bank_account_changed_at": None, "content_hash": "hash-1",
        }

    def get_document(self, document_type: str, document_id: str) -> dict[str, object]:
        invoice = {"id": "INV-1", "payment_block": None}
        return {"document": self.proposal if document_type == "payment_proposal" else invoice}

    def get_supplier(self, supplier_id: str) -> dict[str, object]:
        return {"supplier": {"bank_account": "001", "bank_account_changed_at": None, "payment_block": False}}

    def get_ap_items(self) -> dict[str, object]:
        return {"items": [{"id": "AP-1", "invoice_id": "INV-1"}]}


def test_a_long_review_keeps_its_verdict(env: None) -> None:
    adapter = LocalTrackerAdapter()
    case_id = adapter.create("case", {"process_id": "p2p", "title": "case"}, "k-case").item["id"]
    fields = {"process_id": "p2p", "title": "step", "step_id": "payment_proposal", "role": "payables"}
    adapter.create("step", {**fields, "case_id": case_id}, "k-step")
    created = {"erp_refs": {"document_type": "payment_proposal", "document_id": "PP-1"}}
    chain.append(case_id, "execution", AGENT, "proposed", created, step_id="payment_proposal")
    erp = _ProposalErp(case_id)
    _, check = evidence.make_read_tools(
        tracker=evidence.StepSource(), gateway=evidence.ActionSource(), processes=load_for_service().processes
    )

    for verdict, passed in (("pass", True), ("fail", False)):
        reviewed = [{"document_type": "payment_proposal", "document_id": "PP-1", "content_hash": "hash-1"}]
        data = {"verdict": verdict, "findings": "f" * (chain.BLOB_THRESHOLD_BYTES + 1), "reviewed": reviewed}
        chain.append(case_id, "independent_review", AGENT, "review", data, step_id="payment_proposal")
        assert "_blob" in chain.read(case_id)[-1]["data"]
        rules = [item["rule"] for item in check(case_id=case_id, step_id="payment_proposal")["missing"]]
        assert "CHAIN" not in rules and ("R6" not in rules) is passed
        derived = supplier_payment_authorize.derive({"proposal_id": "PP-1"}, erp, {})
        assert derived["independent_review_passed"] is passed


def test_missing_evidence_named(env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = LocalTrackerAdapter()
    case = adapter.create("case", {"process_id": "o2c", "title": "case"}, "k-case").item
    step = adapter.create(
        "step",
        {"process_id": "o2c", "title": "step", "step_id": "inquiry", "role": "sales", "case_id": case["id"]},
        "k-step",
    ).item
    action_id = "act-1"
    adapter.update(step["id"], {"action_ids": [action_id]}, step["version"])
    ActionStore().create(
        {
            "action_id": action_id,
            "tenant_id": TENANT,
            "case_id": case["id"],
            "step_item_id": step["id"],
            "action_type": "message.send",
            "actor": "sales-agent",
            "state": "simulated",
            "payload": {},
            "payload_hash": "h",
            "policy_version": "v1",
            "created_at": "2026-12-11T00:00:00+00:00",
        }
    )
    simulated = chain.append(case["id"], "simulation", AGENT, "simulated", step_id="inquiry", action_id=action_id)
    claim = {"operation": "claim_item", "item_id": step["id"]}
    claimed = chain.append(case["id"], "work_item_change", AGENT, "claim", claim, step_id="inquiry")
    others = [
        chain.append(case["id"], "work_item_change", AGENT, "change", data, step_id="inquiry")
        for data in (
            {"operation": "create_item", "item_id": "new-1"},  # its call has the id only as an argument
            {"operation": "claim_item"},  # no id, like one of the calls
            {"operation": "rename_item", "item_id": step["id"]},  # not in the table
        )
    ]
    voided = {"state": "expired", "reason": "the derived values changed"}  # only simulated, never submitted
    others.append(chain.append(case["id"], "simulation", AGENT, "void", voided, step_id="inquiry", action_id="act-2"))
    # Same run: complete calls of another action and step, and query calls carrying this step's ids.
    mine = {"action_id": action_id, "item_id": step["id"]}

    def call(name: str, keys: dict[str, str], response_keys: dict[str, str]) -> None:
        data = {"tool_name": name, "keys": keys, "response_keys": response_keys}
        chain.append(case["id"], "tool_call", AGENT, "call", data)

    simulate_keys = {"step_item_id": step["id"], "action_type": "message.send"}
    call("mcp__gateway__simulate_action", simulate_keys, {"action_id": "act-2"})
    call("mcp__tracker__claim_item", {"item_id": "other"}, {})
    call("mcp__tracker__claim_item", {}, {})
    call("mcp__tracker__create_item", {"item_id": "new-1"}, {})
    call("mcp__tracker__rename_item", mine, mine)
    call("mcp__gateway__get_action", mine, mine)
    call("mcp__tracker__get_case", mine, mine)
    call("mcp__tracker__search_items", mine, mine)
    # Another run: exactly the calls this step's records lack.
    monkeypatch.setenv("AIOS_RUN_ID", "run-2")
    context._reset_for_tests()
    call("mcp__gateway__simulate_action", simulate_keys, {"action_id": action_id})
    call("mcp__tracker__claim_item", {"item_id": step["id"]}, {})

    _, check = evidence.make_read_tools(
        tracker=evidence.StepSource(), gateway=evidence.ActionSource(), processes=load_for_service().processes
    )
    result = check(case_id=case["id"], step_id="inquiry")

    assert result["complete"] is False
    text = " ".join(item["message"] for item in result["missing"])
    for kind in ("policy_evaluation", "approval", "execution", "verification"):
        assert f"動作 {action_id} (message.send) 缺少 {kind} 紀錄" in text
    unmatched = [item["message"].split()[1] for item in result["missing"] if item["rule"] == "R5"]
    assert unmatched == [simulated, claimed, *others]


def _case_with_step() -> tuple[str, str]:
    """An o2c case whose ``inquiry`` step has a work item; returns both ids."""
    adapter = LocalTrackerAdapter()
    case_id = adapter.create("case", {"process_id": "o2c", "title": "case"}, "k-case").item["id"]
    fields = {"process_id": "o2c", "title": "step", "step_id": "inquiry", "role": "sales", "case_id": case_id}
    return case_id, adapter.create("step", fields, "k-step").item["id"]


def _record(case_id: str, kind: str, data: dict[str, Any] | None = None, action_id: str | None = None,
            step_id: str = "inquiry") -> str:
    return chain.append(case_id, kind, AGENT, kind, data or {}, step_id=step_id, action_id=action_id)


def _intent(case_id: str, tool: str, tool_use_id: str, keys: dict[str, str]) -> None:
    data = {"tool_name": tool, "tool_use_id": tool_use_id, "input_hash": "h", "keys": keys}
    chain.append(case_id, "tool_intent", AGENT, tool, data)


def _unmatched(case_id: str, step_id: str = "inquiry") -> list[str]:
    """Record ids that rule R5 reports for the step."""
    _, check = evidence.make_read_tools(
        tracker=evidence.StepSource(), gateway=evidence.ActionSource(), processes=load_for_service().processes
    )
    missing = check(case_id=case_id, step_id=step_id)["missing"]
    return [item["message"].split()[1] for item in missing if item["rule"] == "R5"]


def test_xaios296_ac3_an_execute_action_intent_covers_its_records(env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    case_id, _ = _case_with_step()
    records = [
        _record(case_id, "execution", action_id="act-1"),
        _record(case_id, "verification", action_id="act-1"),
        _record(case_id, "approval", {"decision": "approved"}, action_id="act-1"),
    ]
    execute, keys = "mcp__gateway__execute_action", {"action_id": "act-1"}
    _intent(case_id, execute, " ", keys)  # no tool_use_id: cannot be paired with a tool_call, so never used
    _intent(case_id, "mcp__gateway__get_action", "toolu_query", keys)  # another tool, same action id
    monkeypatch.setenv("AIOS_RUN_ID", "run-2")
    context._reset_for_tests()
    _intent(case_id, execute, "toolu_other_run", keys)
    monkeypatch.setenv("AIOS_RUN_ID", "run-1")
    context._reset_for_tests()
    assert _unmatched(case_id) == records

    _intent(case_id, execute, "toolu_1", keys)

    assert _unmatched(case_id) == []


def test_xaios296_ac4_intents_of_calls_numbered_by_the_response_match_by_step(env: None) -> None:
    case_id, item_id = _case_with_step()
    for action_id, step_item, action_type in (
        ("act-1", item_id, "message.send"),
        ("act-2", item_id, "quote.issue"),  # another action type
        ("act-3", "other-item", "message.send"),  # another step
    ):
        ActionStore().create({
            "action_id": action_id, "tenant_id": TENANT, "case_id": case_id, "step_item_id": step_item,
            "action_type": action_type, "actor": "sales-agent", "state": "simulated", "payload": {},
            "payload_hash": "h", "policy_version": "v1", "created_at": "2026-12-11T00:00:00+00:00",
        })
    _intent(case_id, "mcp__gateway__simulate_action", "toolu_1",
            {"step_item_id": item_id, "action_type": "message.send"})
    _intent(case_id, "mcp__tracker__create_item", "toolu_2", {"step_id": "inquiry"})
    _record(case_id, "policy_evaluation", action_id="act-1")
    _record(case_id, "simulation", action_id="act-1")
    other_type = _record(case_id, "simulation", action_id="act-2")
    other_step = _record(case_id, "simulation", action_id="act-3")
    _record(case_id, "work_item_change", {"operation": "create_item", "item_id": "new-1"})
    created_elsewhere = _record(
        case_id, "work_item_change", {"operation": "create_item", "item_id": "new-2"}, step_id="quote")

    assert _unmatched(case_id) == [other_type, other_step]
    assert _unmatched(case_id, "quote") == [created_elsewhere]


def test_xaios296_ac5_an_intent_with_its_tool_call_is_not_used(env: None, tmp_path: Path) -> None:
    case_id, item_id = _case_with_step()
    ActionStore().create({
        "action_id": "act-1", "tenant_id": TENANT, "case_id": case_id, "step_item_id": item_id,
        "action_type": "message.send", "actor": "o2c-sales", "state": "simulated", "payload": {},
        "payload_hash": "h", "policy_version": "v1", "created_at": "2026-12-11T00:00:00+00:00",
    })
    keys = {"step_item_id": item_id, "action_type": "message.send"}
    hook_input = {
        "tool_name": "mcp__gateway__simulate_action", "agent_type": "o2c-sales", "tool_use_id": "toolu_1",
        "tool_input": {"actor": "o2c-sales", **keys}, "tool_response": {"action_id": "act-other"},
    }
    hook_env = {k: v for k, v in os.environ.items() if not k.startswith(("AIOS_", "CLAUDE_"))}
    hook_env.update(AIOS_MODE="runtime", AIOS_TENANT=TENANT, AIOS_DATA_DIR=str(tmp_path / "data"),
                    AIOS_RUN_ID="run-1", AIOS_CASE_ID=case_id)
    for hook in ("pretool_guard.py", "posttool_trace.py"):
        done = subprocess.run([sys.executable, str(HOOKS / hook)], input=json.dumps(hook_input), env=hook_env,
                              capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
        assert done.returncode == 0, done.stderr
    ingest("run-1")
    intent, call = chain.read(case_id, ["tool_intent"]), chain.read(case_id, ["tool_call"])
    assert [r["data"]["tool_use_id"] for r in intent] == [r["data"]["tool_use_id"] for r in call] == ["toolu_1"]
    evaluated = _record(case_id, "policy_evaluation", action_id="act-1")

    # The intent alone would fit (same step and action type), but its tool_call reports another action.
    assert _unmatched(case_id) == [evaluated]

    _intent(case_id, "mcp__gateway__simulate_action", "toolu_2", keys)  # a second call, its tool_call lost
    assert _unmatched(case_id) == []
