"""Acceptance tests of ``aios.tools.approve`` (XAIOS-57): one test per criterion (D45)."""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import context
from aios.common.config import load_for_service
from aios.evidence import chain
from aios.tools import approve
from aios.tracker.rules import TrackerRules

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"


@dataclass
class Env:
    adapter: LocalTrackerAdapter
    rules: TrackerRules
    case_id: str
    approval_id: str


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AIOS_RUN_ID", "run-ctx")
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    config = load_for_service()
    adapter = LocalTrackerAdapter()
    rules = TrackerRules(adapter, roster=config.roster, processes=config.processes)
    case_id = adapter.create("case", {"process_id": "o2c", "title": "case-1"}, "case-1").item["id"]
    approval = adapter.create(
        "approval",
        {
            "case_id": case_id,
            "process_id": "o2c",
            "title": "approve payment",
            "action_id": "act-1",
            "approver_role": "finance_manager",
            "payload_hash": "h1",
        },
        "approval-1",
    ).item
    yield Env(adapter, rules, case_id, approval["id"])
    context._reset_for_tests()


def test_ac1_authorised_human_approves(env):
    code = approve.main([env.approval_id, "--as", "human:fin.mgr", "--decision", "approved", "--note", "ok"])
    assert code == 0
    item = env.rules.get_item(env.approval_id)["item"]
    assert (item["status"], item["decided_by"], item["decision_note"]) == ("approved", "human:fin.mgr", "ok")
    assert item["decided_at"]
    assert "invalid_decision" not in item


def test_ac2_decider_without_role_is_invalid_on_read(env):
    code = approve.main([env.approval_id, "--as", "human:sales.mgr", "--decision", "approved"])
    assert code == 0
    item = env.rules.get_item(env.approval_id)["item"]
    assert item["status"] == "pending"
    assert item["invalid_decision"]["reason"] == "missing_approver_role"
    denials = [r for r in chain.read(env.case_id) if r["kind"] == "guard_denial"]
    assert [r["data"]["rule"] for r in denials] == ["invalid_decision"]
    assert denials[0]["data"]["approval_id"] == env.approval_id


def test_ac1_right_approver_decides_after_an_invalid_decision(env, monkeypatch):
    """XAIOS-321 AC1: nothing reads the item between the invalid decision and the valid one."""
    real = LocalTrackerAdapter.resolve_human

    def two_finance_managers(self, user_ref):  # a second holder of the role, for the last part
        return real(self, user_ref) | ({"finance_manager"} if user_ref == "human:controller" else set())

    monkeypatch.setattr(LocalTrackerAdapter, "resolve_human", two_finance_managers)

    def decide(who: str, decision: str) -> int:
        return approve.main([env.approval_id, "--as", who, "--decision", decision])

    assert decide("human:sales.mgr", "rejected") == 0
    invalid = env.adapter.get(env.approval_id)
    assert decide("human:credit.mgr", "approved") == 1  # no role either: nothing changes
    assert env.adapter.get(env.approval_id) == invalid
    assert decide("human:fin.mgr", "approved") == 0
    item = env.rules.get_item(env.approval_id)["item"]
    assert (item["status"], item["decided_by"]) == ("approved", "human:fin.mgr")
    assert "invalid_decision" not in item
    [denial] = [r for r in chain.read(env.case_id) if r["kind"] == "guard_denial"]
    data = denial["data"]
    assert (data["rule"], data["approval_id"]) == ("invalid_decision", env.approval_id)
    assert (data["decided_by"], data["stored_status"]) == ("human:sales.mgr", "rejected")
    assert denial["refs"][0]["version"] == invalid["version"]
    decided = env.adapter.get(env.approval_id)
    assert decide("human:controller", "rejected") == 1  # holds the role, but the decision is valid
    assert env.adapter.get(env.approval_id) == decided

    # The gateway accepts the decision, then its decider loses the role: it still cannot be replaced.
    gateway = {"type": "service", "id": "gateway"}
    chain.append(env.case_id, "approval", gateway, "approved", data={"item_id": env.approval_id})
    monkeypatch.setattr(
        LocalTrackerAdapter, "resolve_human",
        lambda self, ref: frozenset({"finance_manager"} if ref == "human:controller" else ()),
    )  # fmt: skip
    records = chain.read(env.case_id)
    assert decide("human:controller", "rejected") == 1
    env.rules.expire_approval("act-1", "run-ctx")
    assert env.adapter.get(env.approval_id) == decided
    assert chain.read(env.case_id) == records
    with next(Path(os.environ["AIOS_DATA_DIR"]).rglob(f"{env.case_id}.jsonl")).open("ab") as handle:
        handle.write(b"damaged")  # a chain that cannot be checked changes nothing either
    assert decide("human:controller", "rejected") == 4
    assert env.adapter.get(env.approval_id) == decided


def test_ac2_cancelling_expires_an_invalidly_decided_approval(env):
    """XAIOS-321 AC2: what the gateway calls on cancel_action."""
    assert approve.main([env.approval_id, "--as", "human:sales.mgr", "--decision", "approved"]) == 0
    env.rules.expire_approval("act-1", "run-ctx")
    assert env.rules.get_item(env.approval_id)["item"]["status"] == "expired"
    assert env.rules.get_case(env.case_id)["open_approvals"] == []
    denials = [r for r in chain.read(env.case_id) if r["kind"] == "guard_denial"]
    assert [r["data"]["rule"] for r in denials] == ["invalid_decision"]


def test_ac3_approve_is_not_an_mcp_tool():
    tools = yaml.safe_load((REPO / "contracts" / "tracker.tools.yaml").read_text(encoding="utf-8"))["tools"]
    assert not [name for name in tools if "approve" in name]
    for module in (REPO / "services" / "aios" / "servers").rglob("*.py"):
        assert "aios.tools.approve" not in module.read_text(encoding="utf-8"), module
