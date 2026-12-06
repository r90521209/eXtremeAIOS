"""In-memory tracker and gateway plus a record builder for the completeness tests (XAIOS-31)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from copy import deepcopy
from typing import Any

import pytest
from aios.common import context
from aios.evidence import chain
from aios.evidence.completeness import ActionRequest, StepItem

CASE = "case-1"
AGENT = {"type": "agent", "id": "sales-agent"}
SERVICE = {"type": "service", "id": "gateway"}

HUMAN_APPROVAL = {
    "decision": "approved",
    "decided_by": "alice",
    "decider_role": "finance_manager",
    "decided_at": "2026-12-06T08:00:00+00:00",
}
AUTO_APPROVAL = {"decision": "auto_by_policy", "gate_mode": "conditional", "policy_version": "p-1"}


class FakeTracker:
    def __init__(self, process_id: str | None = "o2c", items: dict[str, StepItem] | None = None):
        self._process_id = process_id
        self.items = items or {}

    def process_id(self, case_id: str) -> str | None:
        return self._process_id

    def step_item(self, case_id: str, step_id: str) -> StepItem | None:
        return self.items.get(step_id)


class FakeGateway:
    def __init__(self, requests: Sequence[ActionRequest] = ()):
        self.requests = list(requests)

    def requests_for_step_item(self, step_item_id: str) -> list[ActionRequest]:
        return [r for r in self.requests if r.step_item_id == step_item_id]

    def get_request(self, action_id: str) -> ActionRequest | None:
        return next((r for r in self.requests if r.action_id == action_id), None)


def rec(
    key: str,
    kind: str,
    step: str | None,
    *,
    action: str | None = None,
    run: str = "r1",
    actor: dict[str, str] = SERVICE,
    **data: Any,
) -> dict[str, Any]:
    return {
        "key": key,
        "kind": kind,
        "step": step,
        "action": action,
        "run": run,
        "actor": actor,
        "data": data,
    }


def action_records(step: str, aid: str, approval: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        rec(f"{aid}.simulation", "simulation", step, action=aid),
        rec(f"{aid}.policy_evaluation", "policy_evaluation", step, action=aid),
        rec(f"{aid}.approval", "approval", step, action=aid, **approval),
        rec(f"{aid}.execution", "execution", step, action=aid),
        rec(f"{aid}.verification", "verification", step, action=aid),
    ]


def complete_records() -> list[dict[str, Any]]:
    """A complete chain for quote, invoice and contract; tests remove or change one thing."""
    out = [
        rec("tc.tracker", "tool_call", None, tool_name="mcp__tracker__claim_item"),
        rec("tc.gateway.r1", "tool_call", None, tool_name="mcp__gateway__submit_action"),
        rec("tc.gateway.r2", "tool_call", None, run="r2", tool_name="mcp__gateway__execute_action"),
        # quote: gateway verification, one auto_by_policy action A1 (its execution ran in run r2)
        rec("q.claim", "work_item_change", "quote", operation="claim_item", to_status="in_progress"),
        rec("q.decision", "decision", "quote", actor=AGENT),
    ]
    a1 = action_records("quote", "A1", AUTO_APPROVAL)
    for r in a1:
        if r["kind"] == "execution":
            r["run"] = "r2"
    out += a1
    out += [
        rec("q.done", "work_item_change", "quote", to_status="done"),
        # invoice: independent verification, one human-approved action A2
        rec("i.claim", "work_item_change", "invoice", operation="claim_item", to_status="in_progress"),
        rec("i.decision", "decision", "invoice", actor=AGENT),
        *action_records("invoice", "A2", HUMAN_APPROVAL),
        rec("i.review", "independent_review", "invoice", actor=AGENT, verdict="pass"),
        rec("i.done", "work_item_change", "invoice", to_status="done"),
        # contract: skipped because of a case fact; no claim, no actions
        rec("c.decision", "decision", "contract", actor=AGENT, data_refs=["case.quote.amount_twd"]),
        rec("c.skipped", "work_item_change", "contract", to_status="cancelled", outcome="skipped"),
    ]
    return out


def complete_tracker() -> FakeTracker:
    return FakeTracker(
        items={
            "quote": StepItem("W-q", "done", None, ("A1",)),
            "invoice": StepItem("W-i", "done", None, ("A2",)),
            "contract": StepItem("W-c", "cancelled", "skipped", ()),
        }
    )


def complete_gateway() -> FakeGateway:
    return FakeGateway(
        [
            ActionRequest("A1", "quote.issue", "verified", "W-q"),
            ActionRequest("A2", "invoice.issue", "verified", "W-i"),
        ]
    )


def drop(records: list[dict[str, Any]], *keys: str) -> list[dict[str, Any]]:
    return [r for r in records if r["key"] not in keys]


def change(
    records: list[dict[str, Any]], key: str, fn: Callable[[dict[str, Any]], None]
) -> list[dict[str, Any]]:
    out = deepcopy(records)
    for r in out:
        if r["key"] == key:
            fn(r)
    return out


class Writer:
    """Writes records with chain.append, switching the run id through the environment."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.monkeypatch = monkeypatch

    def write(self, records: list[dict[str, Any]], case_id: str = CASE) -> dict[str, str]:
        ids: dict[str, str] = {}
        for r in records:
            self.monkeypatch.setenv("AIOS_RUN_ID", r["run"])
            context._reset_for_tests()
            ids[r["key"]] = chain.append(
                case_id,
                r["kind"],
                r["actor"],
                r["key"],
                data=r["data"],
                step_id=r["step"],
                action_id=r["action"],
            )
        self.monkeypatch.setenv("AIOS_RUN_ID", "r1")
        context._reset_for_tests()
        return ids
