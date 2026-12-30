"""XAIOS-286 (D70): the tracker reads the contract back from the ERP before a contract step completes."""

from __future__ import annotations

import pytest
from aios.common.config import load_for_service
from aios.common.errors import ToolError
from aios.tracker.rules import TrackerRules
from test_tracker_rules import (
    env,  # noqa: F401 - fixture
)

ACTORS = {"o2c": ("o2c-sales", "contract"), "p2p": ("p2p-sourcing", "purchase_contract")}
FACTS = {"contract": {"id": "K-1", "signed_at": "2026-01-01T00:00:00Z"}}


def contract_step(env, process_id, documents):  # noqa: F811
    """An in_progress contract step of a fresh case; the tracker reads ``documents`` as its ERP."""
    config = load_for_service()
    actor, _ = ACTORS[process_id]
    case_id = env.case(f"{process_id}-case", process_id)
    other = env.case(f"{process_id}-other", process_id)
    docs = {key: {**doc, "case_id": case_id if doc["case_id"] == "own" else other} for key, doc in documents.items()}

    def erp_read(name, args):
        assert name == "get_document"
        doc = docs.get((args["doc_type"], args["doc_id"]))
        return {"document": doc} if doc else {"error": {"code": "NOT_FOUND"}}

    env.adapter.set_facts(case_id, FACTS, env.adapter.get(case_id)["version"])
    item_id = env.adapter.create(
        "step",
        {"case_id": case_id, "process_id": process_id, "step_id": "contract", "role": config.processes[process_id]["steps"]["contract"]["role"], "status": "ready"},
        f"direct-{process_id}",
    ).item["id"]
    rules = TrackerRules(env.adapter, roster=config.roster, processes=config.processes,
                         business_rules=config.tenant["business_rules"], erp_read=erp_read)
    rules.claim_item(actor, "run-arg", item_id, 20)

    def finish():
        return rules.transition_item(actor, "run-arg", item_id, "done", env.adapter.get(item_id)["version"], note="x")

    return item_id, rules, finish


@pytest.mark.parametrize("case", ["sent_for_signature", "other_case", "missing", "no_erp"])
def test_unsigned_foreign_missing_or_unreadable_contract_is_refused(env, case):  # noqa: F811
    docs = {
        "sent_for_signature": {("contract", "K-1"): {"case_id": "own", "status": "sent_for_signature"}},
        "other_case": {("contract", "K-1"): {"case_id": "other", "status": "signed"}},
        "missing": {},
        "no_erp": {("contract", "K-1"): {"case_id": "own", "status": "signed"}},
    }[case]
    item_id, rules, finish = contract_step(env, "o2c", docs)
    if case == "no_erp":
        rules._erp_read = None
    before = env.adapter.get(item_id)
    with pytest.raises(ToolError) as caught:
        finish()
    assert caught.value.code == "EXIT_CRITERIA_EVIDENCE_MISSING"
    assert "ERP check get_document" in caught.value.message
    assert env.adapter.get(item_id) == before


@pytest.mark.parametrize("process_id", ["o2c", "p2p"])
def test_signed_contract_of_the_case_completes(env, process_id):  # noqa: F811
    doc_type = ACTORS[process_id][1]
    _, _, finish = contract_step(env, process_id, {(doc_type, "K-1"): {"case_id": "own", "status": "signed"}})
    assert finish()["item"]["status"] == "done"
