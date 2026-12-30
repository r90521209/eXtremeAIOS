"""XAIOS-137 AC1: check_step_completeness reads the real tracker and gateway sources.

A step whose action request only has a simulation record is reported incomplete, and ``missing``
names the evidence the action lacks. XAIOS-297 AC2: a review stored as a blob is still read, by
rule R6 and by ``supplier_payment.authorize``. Everything lives under ``tmp_path``.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import context
from aios.common.config import load_for_service
from aios.evidence import chain
from aios.gateway.actions import supplier_payment_authorize
from aios.gateway.store import ActionStore
from aios.servers import evidence

TENANT = "demo-tw-mfg"
AGENT = {"type": "agent", "id": "sales-agent"}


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
            "ap_item_id": "AP-1", "bank_account": "001", "bank_account_changed_at": None,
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
    created = {"erp_refs": {"document_id": "PP-1"}}
    chain.append(case_id, "execution", AGENT, "proposed", created, step_id="payment_proposal")
    erp = _ProposalErp(case_id)
    _, check = evidence.make_read_tools(
        tracker=evidence.StepSource(), gateway=evidence.ActionSource(), processes=load_for_service().processes
    )

    for verdict, passed in (("pass", True), ("fail", False)):
        data = {"verdict": verdict, "findings": "f" * (chain.BLOB_THRESHOLD_BYTES + 1)}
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
